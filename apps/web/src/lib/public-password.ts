// The demo's published password (4.11): the staff sign-ins but the admin's, and the inbox.
// Set only on the demo (SOLVESTAR_PUBLIC_PASSWORD); elsewhere the tour says to ask the host.

export const STAFF_PHRASE = "the console password from your host";
export const INBOX_PHRASE = "the inbox password from your host";

export function publicPassword(): string | undefined {
  return process.env.SOLVESTAR_PUBLIC_PASSWORD || undefined;
}

/** The tour's text with the published password in place of asking the host, if there is one. */
export function withPublicPassword(guide: string, password: string | undefined): string {
  if (!password) return guide;
  const shown = `the password \`${password}\``;
  return guide.replaceAll(STAFF_PHRASE, shown).replaceAll(INBOX_PHRASE, shown);
}
