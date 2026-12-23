"use client";

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import type { components } from "@/generated/api";
import { readJson, writeJson } from "@/lib/api/bff-client";
import { deviceFingerprint } from "@/lib/device";

/**
 * The citizen's half of §21.2 — G16, FE-3.
 *
 * Every request carries the reporting device's id in `X-Nemesis-Device`, the
 * same id `ReportFlow` sent when the report was filed (ADR-0078). That id is
 * the only thing connecting this browser to its reports, which is why the
 * prompt appears on the phone that filed and nowhere else.
 */

export type PendingConfirmation = components["schemas"]["PendingConfirmation"];
export type CitizenMessages = components["schemas"]["CitizenMessageList"];
export type CitizenMessage = components["schemas"]["CitizenMessage"];
export type Streak = components["schemas"]["StreakResponse"];
export type ConfirmationResult = components["schemas"]["ConfirmationResult"];

export interface CitizenClosures {
  readonly pending: readonly PendingConfirmation[] | null;
  readonly messages: CitizenMessages | null;
  readonly streak: Streak | null;
}

const KEY = ["citizen", "closures"] as const;

function deviceHeaders(): HeadersInit {
  return { "X-Nemesis-Device": deviceFingerprint() };
}

export function useCitizenClosures(): UseQueryResult<CitizenClosures> {
  return useQuery({
    queryKey: KEY,
    queryFn: () => readJson<CitizenClosures>("/api/closures", deviceHeaders()),
    // A question with a 48-hour window does not need a tight poll; the socket
    // is not subscribed to here (it carries no device scoping), so a minute
    // is the bound on how stale an open question can be on a page left open.
    refetchInterval: 60_000,
  });
}

export function useAnswer(): UseMutationResult<
  ConfirmationResult,
  Error,
  { readonly confirmationId: string; readonly confirmed: boolean; readonly reason: string }
> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ confirmationId, confirmed, reason }) =>
      writeJson<ConfirmationResult>(
        `/api/closures/${confirmationId}`,
        { confirmed, ...(reason.trim() === "" ? {} : { reason: reason.trim() }) },
        { headers: deviceHeaders() },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: KEY });
      // The report's own status moves when the job closes or reopens.
      void queryClient.invalidateQueries({ queryKey: ["complaint"] });
    },
  });
}

export function useMarkRead(): UseMutationResult<null, Error, string> {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (notificationId: string) =>
      writeJson<null>(`/api/closures/messages/${notificationId}`, null, {
        headers: deviceHeaders(),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: KEY });
    },
  });
}
