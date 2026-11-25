"use client";

// A store's settings for its admins: the chat widget's look, the policy for the agent's
// actions (each save a new version, based on the version shown), and the rollout stages.

import { startTransition, useActionState } from "react";

import { type ActionResult, savePolicy, saveStage, saveTheme } from "@/app/console/actions";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { PolicySource, Rollout, Stage, StageSetting, Theme } from "@/lib/console/api";

const STAGE_NAMES: Record<Stage, string> = {
  off: "Off: the team answers",
  shadow: "Shadow: the team answers, the AI's replies are recorded",
  production: "Production: the AI answers",
};

/** The store's default stage, then one row per intent (its own stage, or the default).
 *  `times`: when each was set, by intent ("*" for the default), formatted on the server. */
export function RolloutForm({
  store,
  rollout,
  times,
}: {
  store: string;
  rollout: Rollout;
  times: Record<string, string>;
}) {
  return (
    <table className="w-full text-sm">
      <tbody>
        <StageRow
          store={store}
          intent="*"
          label="All conversations (the default)"
          setting={rollout.default}
          time={times["*"]}
          stages={rollout.stages}
        />
        {Object.entries(rollout.intents).map(([intent, setting]) => (
          <StageRow
            key={intent}
            store={store}
            intent={intent}
            label={intentLabel(intent)}
            setting={setting}
            time={times[intent]}
            stages={rollout.stages}
            fallback={rollout.default.stage}
          />
        ))}
      </tbody>
    </table>
  );
}

function StageRow({
  store,
  intent,
  label,
  setting,
  time,
  stages,
  fallback,
}: {
  store: string;
  intent: string;
  label: string;
  setting: StageSetting | null;
  time?: string;
  stages: Stage[];
  fallback?: Stage; // for an intent: the store's default, which it takes without its own
}) {
  const [state, save, saving] = useActionState<ActionResult, FormData>(
    saveStage.bind(null, store, intent),
    {},
  );
  return (
    <tr className="border-t align-top" data-intent={intent}>
      <th scope="row" className="py-2 pr-3 text-left font-medium">
        {label}
        {setting?.updated_by && (
          <span className="block text-xs font-normal text-muted-foreground">
            Set by {setting.updated_by}, {time}
          </span>
        )}
      </th>
      <td className="py-2">
        {/* Submitted here rather than as the form's action: React resets a form after its
            action, which puts the select back to the stage the page first showed, not the
            one just saved. */}
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            startTransition(() => save(form));
          }}
          className="flex flex-wrap items-center gap-2"
        >
          <select
            name="stage"
            aria-label={`Stage for ${label}`}
            defaultValue={setting?.stage ?? "default"}
            className="rounded-md border px-2 py-1"
          >
            {fallback && <option value="default">Store default ({fallback})</option>}
            {stages.map((stage) => (
              <option key={stage} value={stage}>
                {STAGE_NAMES[stage]}
              </option>
            ))}
          </select>
          <Button size="sm" variant="outline" disabled={saving}>
            Save
          </Button>
          <Result state={state} />
        </form>
      </td>
    </tr>
  );
}

function intentLabel(intent: string): string {
  const words = intent.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function ThemeForm({ store, theme }: { store: string; theme: Theme }) {
  const [state, save, saving] = useActionState<ActionResult, FormData>(
    saveTheme.bind(null, store),
    {},
  );
  return (
    <form action={save} className="space-y-3">
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" name="use_color" defaultChecked={theme.color !== null} />
        Brand colour
        <input
          type="color"
          name="color"
          aria-label="Colour"
          defaultValue={theme.color ?? "#171717"}
          className="h-8 w-12 cursor-pointer"
        />
      </label>
      <label className="block text-sm">
        Logo URL (https; empty for none)
        <input
          name="logo_url"
          type="url"
          defaultValue={theme.logo_url ?? ""}
          placeholder="https://"
          className="mt-1 w-full rounded-md border px-3 py-1.5"
        />
      </label>
      <Button size="sm" disabled={saving}>
        Save theme
      </Button>
      <Result state={state} />
    </form>
  );
}

export function PolicyEditor({ store, policy }: { store: string; policy: PolicySource }) {
  const [state, save, saving] = useActionState<ActionResult, FormData>(
    savePolicy.bind(null, store, policy.version),
    {},
  );
  return (
    <form action={save} className="space-y-3">
      <Textarea
        name="source"
        aria-label="Policy"
        defaultValue={policy.source}
        rows={24}
        spellCheck={false}
        className="font-mono text-xs"
      />
      <Button size="sm" disabled={saving}>
        Save as version {policy.version + 1}
      </Button>
      <Result state={state} />
    </form>
  );
}

function Result({ state }: { state: ActionResult }) {
  if (state.error) {
    return (
      <p role="alert" className="text-sm whitespace-pre-wrap text-destructive">
        {state.error}
      </p>
    );
  }
  return state.saved ? (
    <p role="status" className="text-sm text-muted-foreground">
      {state.saved}
    </p>
  ) : null;
}
