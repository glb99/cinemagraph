import { Button } from "@/components/ui/button";
import { useSatelliteLifecycle } from "@/hooks/useSatelliteLifecycle";

/** The "initial configuration" flow for one satellite (docs/DESIGN.md sec
 * 5.11): a read-only diagnosis, an Initialize action with live progress, and
 * a Cleanup action once ready -- modeled on ACE-Step's own Gradio
 * initialization screen. One shared component for every satellite that
 * supports the lifecycle contract (clipseg/stable-audio/sdxl), rather than
 * bespoke per-tab logic, since the four routes it drives
 * (GET /satellites/{name}/diagnose|status, POST .../initialize|cleanup) are
 * identical across all three.
 *
 * The caller decides *whether* to render this at all -- see image.tsx/
 * sfx.tsx, which only mount it once the satellite's container is actually
 * reachable (engineState === "ready"); when it isn't, ConfigHint already
 * covers "here's how to start the container", and this panel would have
 * nothing to diagnose against. */
export function SatelliteInitPanel({ satellite, label }: { satellite: string; label: string }) {
  const { status, diagnosis, events, error, isBusy, initialize, cleanup } =
    useSatelliteLifecycle(satellite);

  if (status === "ready") {
    return (
      <div className="flex items-center justify-between rounded-lg border border-border bg-foreground/5 px-3 py-2 text-sm">
        <span>{label} is loaded and ready.</span>
        <Button type="button" variant="secondary" disabled={isBusy} onClick={cleanup}>
          {isBusy ? "Cleaning up…" : "Clean up"}
        </Button>
      </div>
    );
  }

  const latestEvent = events[events.length - 1];

  return (
    <div className="flex flex-col gap-2 rounded-lg border border-border bg-foreground/5 px-3 py-2.5 text-sm">
      <div className="font-medium">{label}: initial configuration</div>

      {diagnosis ? (
        <ul className="flex flex-col gap-0.5 text-xs">
          <li
            className={diagnosis.cuda_available ? "text-foreground/70" : "text-warning-foreground"}
          >
            {diagnosis.cuda_available ? "✓" : "○"} CUDA{" "}
            {diagnosis.cuda_available
              ? "available"
              : "not available (will run on CPU, if supported)"}
            {diagnosis.device_name ? ` — ${diagnosis.device_name}` : ""}
          </li>
          {diagnosis.checks.map((check) => (
            <li
              key={check.name}
              className={check.ok ? "text-foreground/70" : "text-warning-foreground"}
            >
              {check.ok ? "✓" : "✗"} {check.detail || check.name}
            </li>
          ))}
          {diagnosis.weights_cached === false ? (
            <li className="text-foreground/70">○ Model weights not downloaded yet</li>
          ) : null}
        </ul>
      ) : null}

      {status === "initializing" && latestEvent ? (
        <div className="flex flex-col gap-1">
          <div className="text-xs text-foreground/70">{describeEvent(latestEvent)}</div>
          {typeof latestEvent.step === "number" && typeof latestEvent.total === "number" ? (
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-foreground/10">
              <div
                className="h-full rounded-full bg-primary/60 transition-all"
                style={{
                  width: `${Math.min(100, ((latestEvent.step as number) / Math.max(1, latestEvent.total as number)) * 100)}%`,
                }}
              />
            </div>
          ) : null}
        </div>
      ) : null}

      {error ? <div className="text-xs text-destructive">{error}</div> : null}

      <Button type="button" disabled={isBusy || status === "initializing"} onClick={initialize}>
        {status === "initializing" ? "Initializing…" : "Initialize"}
      </Button>
    </div>
  );
}

function describeEvent(event: {
  phase: string;
  satellite?: unknown;
  step?: unknown;
  total?: unknown;
}): string {
  if (event.phase === "evicting")
    return `Freeing up the GPU (unloading ${String(event.satellite)})…`;
  if (event.phase === "download") return "Downloading model weights…";
  if (typeof event.step === "number" && typeof event.total === "number") {
    return `Loading… (${event.step}/${event.total})`;
  }
  return "Working…";
}
