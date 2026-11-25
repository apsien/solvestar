"use client";

// The chat widget (DESIGN.md §3, FLOWS.md F1). Runs in an iframe that widget.js adds to a
// store's pages, and talks to the api's chat endpoints from the browser.
//
// - The conversation starts with the first message; its reference is kept in sessionStorage,
//   so a reload or another page of the store continues it (the history is reloaded).
// - Replies stream in as they are written, with status lines while the assistant works. The
//   streamed text is provisional: when the reply is done it is replaced by the reply as
//   recorded, which keeps only help-center links, and only then are links clickable.
// - Every message has a client message id. Retrying after a dropped connection resends the
//   same id, so a message that was already answered is not answered twice; the widget
//   reloads the conversation instead.
// - While the conversation is with the support team, the widget checks for new messages
//   every few seconds: replies from a person who took over the chat in the console, and
//   notes the team's systems add.

import { Loader2, MessageCircle, UserRound, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import ReactMarkdown, { type Components } from "react-markdown";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  ChatError,
  type Citation,
  type History,
  type HistoryMessage,
  type WidgetInfo,
  getHistory,
  getWidget,
  sendMessage,
  startConversation,
} from "@/lib/chat";
import { cn } from "@/lib/utils";

const MAX_CHARS = 2000;
const GREETING = "Hi! I can help with orders, shipping, returns, and our products.";
const TALK_TO_PERSON = "I'd like to talk to a person.";
const ESCALATED_NOTICE =
  "Our support team has this conversation. Anything you send here is passed on to them.";
const TAKEN_OVER_NOTICE = "A person from our support team has joined the chat.";
const POLL_MS = 5000;
const UNREACHABLE = "We couldn't reach the chat service. Check your connection and try again.";
const TOO_FAST = "You're sending messages quickly. Please wait a moment, then try again.";
const STILL_REPLYING = "Still replying to your previous message. Try again in a moment.";
const BUSY = "The assistant is busy right now. Please try again in a moment.";

type Message = {
  id: string;
  role: HistoryMessage["role"];
  text: string;
  final: boolean; // the reply as recorded; links are clickable
  status?: string;
  citations?: Citation[];
};

type Outgoing = { text?: string; action?: "talk_to_person"; clientMessageId: string };
type Failure = { message: string; retry?: Outgoing };

export function ChatWidget({ apiUrl, widgetKey }: { apiUrl: string; widgetKey: string }) {
  const [info, setInfo] = useState<WidgetInfo | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [escalated, setEscalated] = useState(false);
  const [takenOver, setTakenOver] = useState(false);
  const [logoFailed, setLogoFailed] = useState(false);
  const [failure, setFailure] = useState<Failure | null>(null);
  const framed = useSyncExternalStore(
    noSubscription,
    () => window.parent !== window, // in widget.js's iframe: show a close button
    () => false,
  );
  const conversation = useRef<string | null>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const storageKey = `solvestar:conversation:${widgetKey}`;

  const showHistory = useCallback((history: History) => {
    setMessages(history.messages.map(fromHistory));
    setEscalated(history.escalated);
    setTakenOver(history.taken_over);
  }, []);

  // With the support team: new messages are added below the ones shown. Each message shown
  // is one recorded in the history, so the messages past their count are the new ones.
  useEffect(() => {
    if (!escalated || busy) {
      return;
    }
    const timer = setInterval(async () => {
      if (!conversation.current) {
        return;
      }
      try {
        const history = await getHistory(apiUrl, widgetKey, conversation.current);
        setMessages((current) =>
          history.messages.length > current.length
            ? [
                ...current,
                ...history.messages
                  .slice(current.length)
                  .map((message, i) => fromHistory(message, current.length + i)),
              ]
            : current,
        );
        setEscalated(history.escalated);
        setTakenOver(history.taken_over);
      } catch {
        // Try again at the next check.
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [escalated, busy, apiUrl, widgetKey]);

  useEffect(() => {
    conversation.current = readStorage(storageKey);
    getWidget(apiUrl, widgetKey)
      .then(setInfo)
      .catch(() => setUnavailable(true));
    if (conversation.current) {
      getHistory(apiUrl, widgetKey, conversation.current)
        .then(showHistory)
        .catch(() => {
          conversation.current = null; // ended or unknown: the next message starts anew
          writeStorage(storageKey, null);
        });
    }
  }, [apiUrl, widgetKey, storageKey, showHistory]);

  useEffect(() => {
    bottom.current?.scrollIntoView?.({ block: "end" });
  }, [messages, failure]);

  function update(id: string, change: (message: Message) => Partial<Message>) {
    setMessages((current) =>
      current.map((message) => (message.id === id ? { ...message, ...change(message) } : message)),
    );
  }

  async function ensureConversation(): Promise<string> {
    if (!conversation.current) {
      conversation.current = await startConversation(apiUrl, widgetKey);
      writeStorage(storageKey, conversation.current);
    }
    return conversation.current;
  }

  async function send(outgoing: Outgoing, retry = false, restarted = false) {
    const replyId = `reply-${outgoing.clientMessageId}`;
    setFailure(null);
    setBusy(true);
    const noticeId = `notice-${outgoing.clientMessageId}`;
    setMessages((current) => [
      ...current.filter((message) => message.id !== replyId && message.id !== noticeId),
      ...(retry
        ? []
        : [
            {
              id: outgoing.clientMessageId,
              role: "customer" as const,
              text: outgoing.text ?? TALK_TO_PERSON,
              final: true,
            },
          ]),
      { id: replyId, role: "assistant", text: "", final: false },
    ]);
    const dropReply = () =>
      setMessages((current) => current.filter((message) => message.id !== replyId));

    try {
      const ref = await ensureConversation();
      let finished = false;
      for await (const event of sendMessage(apiUrl, widgetKey, {
        conversation: ref,
        text: outgoing.text,
        action: outgoing.action,
        client_message_id: outgoing.clientMessageId,
      })) {
        if (event.type === "notice") {
          // Before the reply: what was removed from the customer's message, and why.
          const notice: Message = {
            id: noticeId,
            role: "assistant",
            text: event.text,
            final: true,
          };
          setMessages((current) => {
            const at = current.findIndex((message) => message.id === replyId);
            return [...current.slice(0, at), notice, ...current.slice(at)];
          });
        } else if (event.type === "status") {
          update(replyId, () => ({ status: event.text }));
        } else if (event.type === "delta") {
          update(replyId, (message) => ({ text: message.text + event.text, status: undefined }));
        } else if (event.type === "escalated") {
          setEscalated(true);
        } else if (event.type === "done" && !event.text) {
          dropReply(); // a person has the chat and answers it; the assistant sends nothing
          setEscalated(true);
          finished = true;
        } else if (event.type === "done") {
          update(replyId, () => ({
            text: event.text,
            citations: event.citations,
            final: true,
            status: undefined,
          }));
          setEscalated((current) => current || event.escalated);
          finished = true;
        } else if (event.type === "error") {
          // The turn failed on the server and its id is used up: a retry is a new message.
          dropReply();
          setFailure({
            message: event.message,
            retry: { ...outgoing, clientMessageId: crypto.randomUUID() },
          });
          finished = true;
        }
      }
      if (!finished) {
        throw new TypeError("The reply stream ended early");
      }
    } catch (caught) {
      dropReply();
      if (caught instanceof ChatError && caught.status === 409) {
        if (caught.message === "Duplicate message") {
          // Already answered (the connection dropped before the reply arrived).
          showHistory(await getHistory(apiUrl, widgetKey, conversation.current!));
        } else {
          setFailure({ message: STILL_REPLYING, retry: outgoing });
        }
      } else if (caught instanceof ChatError && caught.status === 404 && !restarted) {
        // The conversation is no longer known: start a new one and send again.
        conversation.current = null;
        writeStorage(storageKey, null);
        setBusy(false);
        return send(outgoing, true, true);
      } else if (caught instanceof ChatError && caught.status === 429) {
        setFailure({ message: TOO_FAST, retry: outgoing });
      } else if (caught instanceof ChatError && caught.status === 503) {
        setFailure({ message: BUSY, retry: outgoing });
      } else {
        setFailure({ message: UNREACHABLE, retry: outgoing });
      }
    } finally {
      setBusy(false);
    }
  }

  function submit() {
    const text = draft.trim();
    if (!text || busy) {
      return;
    }
    setDraft("");
    void send({ text, clientMessageId: crypto.randomUUID() });
    // For the page's analytics (public/widget.js): that a message was sent, not what it said.
    window.parent.postMessage({ type: "solvestar:sent" }, "*");
  }

  // The store's theme (set by its admins in the console): header colour and logo.
  const color = info?.theme?.color ?? undefined;
  const logo = info?.theme?.logo_url ?? undefined;

  if (unavailable) {
    return (
      <Shell>
        <p className="m-auto p-6 text-center text-sm text-muted-foreground">
          Chat is unavailable right now. Please try again later.
        </p>
      </Shell>
    );
  }

  return (
    <Shell>
      <header
        className={cn("flex items-center gap-2 border-b px-4 py-3", color && "text-white")}
        style={color ? { backgroundColor: color } : undefined}
      >
        {logo && !logoFailed ? (
          // eslint-disable-next-line @next/next/no-img-element -- any site's logo, by URL
          <img
            src={logo}
            alt=""
            className="size-6 shrink-0 rounded object-contain"
            onError={() => setLogoFailed(true)} // a wrong URL: the chat icon instead
          />
        ) : (
          <MessageCircle className="size-5 shrink-0" aria-hidden />
        )}
        <div className="min-w-0 flex-1">
          <h1 className="truncate text-sm font-semibold">{info?.brand ?? "Chat"}</h1>
          <p className={cn("text-xs", color ? "text-white/80" : "text-muted-foreground")}>
            AI assistant
          </p>
        </div>
        {framed && (
          <Button
            variant="ghost"
            size="icon"
            className={color ? "hover:bg-white/20 hover:text-white" : undefined}
            aria-label="Close chat"
            onClick={() => window.parent.postMessage({ type: "solvestar:close" }, "*")}
          >
            <X aria-hidden />
          </Button>
        )}
      </header>

      {info && (
        <p role="note" className="border-b bg-muted px-4 py-2 text-xs text-muted-foreground">
          {info.disclosure}
        </p>
      )}

      <div className="flex-1 space-y-3 overflow-y-auto px-4 py-4" aria-live="polite">
        <Bubble role="assistant">{GREETING}</Bubble>
        {messages.map((message) =>
          message.role === "customer" ? (
            <Bubble key={message.id} role="customer">
              {message.text}
            </Bubble>
          ) : message.role === "agent" ? (
            <div key={message.id} className="max-w-[85%] space-y-1">
              <p className="px-1 text-xs text-muted-foreground">Support team</p>
              <Bubble role="agent">{message.text}</Bubble>
            </div>
          ) : (
            <AssistantReply key={message.id} message={message} />
          ),
        )}
        {escalated && (
          <p role="status" className="rounded-md border px-3 py-2 text-xs text-muted-foreground">
            {takenOver ? TAKEN_OVER_NOTICE : ESCALATED_NOTICE}
          </p>
        )}
        {failure && (
          <div
            role="alert"
            data-slot="failure"
            className="flex items-center gap-2 rounded-md border border-destructive/40 px-3 py-2 text-xs text-destructive"
          >
            <span className="flex-1">{failure.message}</span>
            {failure.retry && (
              <Button
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => void send(failure.retry!, true)}
              >
                Retry
              </Button>
            )}
          </div>
        )}
        <div ref={bottom} />
      </div>

      <form
        className="space-y-1 border-t px-3 pt-3 pb-2"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <div className="flex items-end gap-2">
          <Textarea
            aria-label="Message"
            placeholder="Type your message"
            className="max-h-32 min-h-10 resize-none"
            rows={1}
            maxLength={MAX_CHARS}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault();
                submit();
              }
            }}
          />
          <Button
            type="submit"
            disabled={busy || !draft.trim()}
            style={color ? { backgroundColor: color } : undefined}
          >
            Send
          </Button>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="text-muted-foreground"
          disabled={busy || escalated}
          onClick={() => void send({ action: "talk_to_person", clientMessageId: crypto.randomUUID() })}
        >
          <UserRound aria-hidden />
          Talk to a person
        </Button>
      </form>
    </Shell>
  );
}

function fromHistory(message: HistoryMessage, index: number): Message {
  return { id: `history-${index}`, role: message.role, text: message.text, final: true };
}

function Shell({ children }: { children: React.ReactNode }) {
  return <div className="flex h-dvh flex-col bg-background text-sm">{children}</div>;
}

function Bubble({ role, children }: { role: Message["role"]; children: React.ReactNode }) {
  return (
    <div
      data-role={role}
      className={cn(
        "max-w-[85%] rounded-lg px-3 py-2 whitespace-pre-wrap",
        role === "customer" ? "ml-auto bg-primary text-primary-foreground" : "bg-muted",
      )}
    >
      {children}
    </div>
  );
}

function AssistantReply({ message }: { message: Message }) {
  if (!message.text) {
    return (
      <div className="flex items-center gap-2 text-xs text-muted-foreground" role="status">
        <Loader2 className="size-3 animate-spin" aria-hidden />
        {message.status ?? "Thinking…"}
      </div>
    );
  }
  return (
    <div data-role="assistant" data-final={message.final} className="max-w-[85%] space-y-2">
      <div className="space-y-2 rounded-lg bg-muted px-3 py-2">
        <ReactMarkdown components={markdown(message.final)}>{message.text}</ReactMarkdown>
      </div>
      {message.final && message.citations && message.citations.length > 0 && (
        <div className="px-1 text-xs text-muted-foreground">
          <p className="font-medium">Sources</p>
          <ul>
            {message.citations.map((citation) => (
              <li key={citation.url}>
                <a
                  className="underline"
                  href={citation.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {citation.title}
                </a>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function markdown(final: boolean): Components {
  return {
    // Links are clickable only in the reply as recorded, which keeps only help-center links.
    a: ({ href, children }) =>
      final ? (
        <a className="underline" href={href} target="_blank" rel="noopener noreferrer">
          {children}
        </a>
      ) : (
        <span className="underline">{children}</span>
      ),
    ul: ({ children }) => <ul className="list-disc space-y-1 pl-5">{children}</ul>,
    ol: ({ children }) => <ol className="list-decimal space-y-1 pl-5">{children}</ol>,
    img: () => null,
  };
}

function noSubscription() {
  return () => {};
}

// sessionStorage can be unavailable (blocked storage, some private modes): the chat still
// works, but a reload starts a new conversation.
function readStorage(key: string): string | null {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(key: string, value: string | null) {
  try {
    if (value) {
      sessionStorage.setItem(key, value);
    } else {
      sessionStorage.removeItem(key);
    }
  } catch {
    // see readStorage
  }
}
