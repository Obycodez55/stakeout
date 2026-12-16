import type { components } from "@stakeout/api-client";
import { useQuery } from "@tanstack/react-query";

import { api } from "./browser-api";

export function useFollows() {
  return useQuery({
    queryKey: ["follows"],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/follows");
      if (!data) throw new Error(`Couldn't load follows (${response.status})`);
      return data;
    },
  });
}

export function useMe(initialData?: components["schemas"]["Me"]) {
  return useQuery({
    queryKey: ["me"],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/me");
      if (!data) throw new Error(`Couldn't load the account (${response.status})`);
      return data;
    },
    initialData,
  });
}
