// Frontend configuration read at runtime from environment variables injected
// by each Environment. There are no hard-coded Environment values in the
// source code. (Requirement 3.3)

export interface RuntimeConfig {
  backendApiUrl: string | null;
  cognitoUserPoolId: string | null;
  cognitoClientId: string | null;
  awsRegion: string | null;
}

/** Normalizes an environment variable: empty or absent string => null. */
function readVar(source: Record<string, string | undefined>, name: string): string | null {
  const value = source[name];
  if (value === undefined) {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length === 0 ? null : trimmed;
}

/**
 * Reads the Environment configuration. It is invoked per request (the page is
 * `force-dynamic`), so it reflects the variables present in the process at
 * runtime rather than values captured at build time.
 */
export function readRuntimeConfig(
  source: Record<string, string | undefined> = process.env,
): RuntimeConfig {
  return {
    backendApiUrl: readVar(source, "BACKEND_API_URL"),
    cognitoUserPoolId: readVar(source, "COGNITO_USER_POOL_ID"),
    cognitoClientId: readVar(source, "COGNITO_CLIENT_ID"),
    awsRegion: readVar(source, "AWS_REGION"),
  };
}
