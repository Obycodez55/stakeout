import createFetchClient, { type ClientOptions } from "openapi-fetch";

import type { components, paths } from "./schema";

export type { components, paths };

export type GetToken = () => string | null | Promise<string | null>;

export function createClient(getToken: GetToken, options?: ClientOptions) {
  const client = createFetchClient<paths>(options);
  client.use({
    async onRequest({ request }) {
      const token = await getToken();
      if (token) request.headers.set("Authorization", `Bearer ${token}`);
      return request;
    },
  });
  return client;
}
