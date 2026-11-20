"use client";

// A store's settings for its admins: the chat widget's look, and the policy for the agent's
// actions (each save a new version, based on the version shown).

import { useActionState } from "react";

import { type ActionResult, savePolicy, saveTheme } from "@/app/console/actions";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { PolicySource, Theme } from "@/lib/console/api";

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
