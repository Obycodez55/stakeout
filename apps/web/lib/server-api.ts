import "server-only";

import { createClient } from "@stakeout/api-client";

import { mintUserToken } from "./api-token";
import { apiUrl } from "./api-url";

export function serverApi(userId: string) {
  return createClient(async () => (await mintUserToken(userId)).token, { baseUrl: apiUrl() });
}
