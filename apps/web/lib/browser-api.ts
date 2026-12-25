import { createClient } from "@stakeout/api-client";

import { apiUrl } from "./api-url";
import { createTokenStore } from "./token-store";

export const tokens = createTokenStore({
  // A full load, so nothing the signed-out user's pages held stays in memory.
  // eslint-disable-next-line @next/next/no-location-assign-relative-destination
  onSignedOut: () => window.location.assign("/signin"),
});

export const api = createClient(tokens.getToken, { baseUrl: apiUrl(), fetch: tokens.fetch });
