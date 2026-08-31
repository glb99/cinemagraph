import { useCallback, useEffect, useRef, useState } from "react";

import { SatellitesService } from "@/client";
import { errorMessage } from "@/lib/api";

/** A single /diagnose check, mirrored from satellite_runtime.CheckResult. */
export interface SatelliteCheck {
  name: string;
  ok: boolean;
  detail: string;
}

export interface SatelliteDiagnosis {
  cuda_available: boolean;
  device_name: string | null;
  free_vram_mb: number | null;
  total_vram_mb: number | null;
  weights_cached: boolean | null;
  checks: SatelliteCheck[];
  ok: boolean;
}

/** One /initialize SSE event, e.g. {"phase": "load", "step": 1, "total": 7}
 * or {"phase": "evicting", "satellite": "stable-audio"} or {"phase": "ready"}
 * or {"phase": "error", "detail": "..."}. Kept loose (Record) rather than a
 * closed union -- satellite_runtime's own docstring already discloses that
 * phase/step/total are whatever a satellite's own load() callback reports,
 * not a fixed contract this hook should assume it fully knows. */
export type SatelliteProgressEvent = Record<string, unknown> & { phase: string };

export type SatelliteLifecycleStatus = "cold" | "initializing" | "ready" | "busy" | "stuck";

/** Drives one satellite's diagnose/initialize/status/cleanup lifecycle
 * (docs/DESIGN.md sec 5.11) for a single component -- not lifted into the
 * global job store the way render/generate jobs are (useJobs.tsx), so an
 * initialize in progress does not currently survive navigating away from the
 * tab that started it. That's a real, disclosed simplification (see
 * useJobs.tsx's own docstring for why that property matters for renders);
 * revisit if this turns out to matter in practice for a multi-minute cold
 * download too.
 *
 * /initialize is deliberately not called through the generated SDK
 * (SatellitesService.initializeSatellitesNameInitializePost): that client is
 * axios-based and built for a single buffered JSON response, not a streamed
 * one, so this uses a plain `fetch()` and reads the body as SSE -- same
 * reasoning lib/api.ts's jobFileUrl/libraryFileUrl already give for going
 * around the generated client when a route's response shape doesn't fit it.
 */
export function useSatelliteLifecycle(name: string) {
  const [status, setStatus] = useState<SatelliteLifecycleStatus>("cold");
  const [diagnosis, setDiagnosis] = useState<SatelliteDiagnosis | null>(null);
  const [events, setEvents] = useState<SatelliteProgressEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const abortRef = useRef<AbortController | null>(null);

  const refresh = useCallback(async () => {
    try {
      const [diagnoseResp, statusResp] = await Promise.all([
        SatellitesService.diagnoseSatellitesNameDiagnoseGet({ path: { name } }),
        SatellitesService.statusSatellitesNameStatusGet({ path: { name } }),
      ]);
      // Both routes return a plain dict (no response_model, same as
      // GET /effects) -- cast through unknown, matching useEffects' own
      // narrowing of a codegen type that was never told a concrete shape.
      setDiagnosis(diagnoseResp.data as unknown as SatelliteDiagnosis);
      setStatus((statusResp.data as unknown as { status: SatelliteLifecycleStatus }).status);
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, [name]);

  useEffect(() => {
    refresh();
    return () => abortRef.current?.abort();
  }, [refresh]);

  const initialize = useCallback(async () => {
    setIsBusy(true);
    setError(null);
    setEvents([]);
    setStatus("initializing");
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const resp = await fetch(`/satellites/${encodeURIComponent(name)}/initialize`, {
        method: "POST",
        signal: controller.signal,
      });
      if (!resp.ok || !resp.body) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let sawError: string | null = null;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        // SSE frames are separated by a blank line; each frame here is
        // exactly one "data: <json>" line (satellite_runtime never sends
        // multi-line data or other SSE fields).
        const frames = buffer.split("\n\n");
        buffer = frames.pop() ?? "";
        for (const frame of frames) {
          const line = frame.trim();
          if (!line.startsWith("data:")) continue;
          const event = JSON.parse(line.slice("data:".length).trim()) as SatelliteProgressEvent;
          setEvents((prev) => [...prev, event]);
          if (event.phase === "error") sawError = String(event.detail ?? "initialize failed");
        }
      }
      if (sawError) {
        setStatus("cold");
        setError(sawError);
      } else {
        setStatus("ready");
      }
    } catch (err) {
      if (controller.signal.aborted) return;
      setStatus("cold");
      setError(errorMessage(err));
    } finally {
      setIsBusy(false);
      abortRef.current = null;
    }
  }, [name]);

  const cleanup = useCallback(async () => {
    setIsBusy(true);
    setError(null);
    try {
      await SatellitesService.cleanupSatellitesNameCleanupPost({ path: { name } });
      setStatus("cold");
      setEvents([]);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setIsBusy(false);
    }
  }, [name]);

  return { status, diagnosis, events, error, isBusy, refresh, initialize, cleanup };
}
