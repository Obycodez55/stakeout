import type { components } from "@stakeout/api-client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { errorMessage } from "./api-error";
import { api } from "./browser-api";

type FollowList = components["schemas"]["FollowList"];

export function useFollows(initialData?: FollowList) {
  return useQuery({
    queryKey: ["follows"],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/follows");
      if (!data) throw new Error(`Couldn't load follows (${response.status})`);
      return data;
    },
    initialData,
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

export function triggersQuery(streamId: string) {
  return {
    queryKey: ["triggers", streamId],
    queryFn: async () => {
      const { data, response } = await api.GET("/v1/streams/{stream_uuid}/triggers", {
        params: { path: { stream_uuid: streamId } },
      });
      if (!data) throw new Error(`Couldn't load triggers (${response.status})`);
      return data;
    },
  };
}

type FollowPatch = components["schemas"]["FollowPatch"];
// The generated type requires defaulted fields; the API changes only what's sent.
type FollowChanges = Partial<FollowPatch>;

export function useUpdateFollow(streamId: string) {
  const queries = useQueryClient();
  return useMutation({
    mutationFn: async (changes: FollowChanges) => {
      const { data, error } = await api.PATCH("/v1/follows/{stream_uuid}", {
        params: { path: { stream_uuid: streamId } },
        body: changes as FollowPatch,
      });
      if (!data) throw new Error(errorMessage(error));
    },
    onMutate: async (changes) => {
      await queries.cancelQueries({ queryKey: ["follows"] });
      const before = queries.getQueryData<FollowList>(["follows"]);
      queries.setQueryData<FollowList>(
        ["follows"],
        (list) =>
          list && {
            items: list.items.map((item) =>
              item.stream.id === streamId ? ({ ...item, ...changes } as typeof item) : item,
            ),
          },
      );
      return { before };
    },
    onError: (_error, _changes, context) => queries.setQueryData(["follows"], context?.before),
    onSettled: () => queries.invalidateQueries({ queryKey: ["follows"] }),
  });
}
