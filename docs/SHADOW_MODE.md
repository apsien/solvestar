# Shadow mode: the AI processes conversations in the background

What shadow mode is in general, how it works in SolveStar, what it's for, how to turn it on and off, and how to use it when a store starts with SolveStar and when SolveStar changes. The design is in [DESIGN.md §4.4 and §10](DESIGN.md#44-shadow-mode), the flow in [FLOWS.md F8](FLOWS.md), the tables in [DATA_MODEL.md](DATA_MODEL.md), and a hands-on tour in [TRY_SOLVESTAR.md §7.3](TRY_SOLVESTAR.md).

## 1. What shadow mode is

Shadow mode (also called a shadow deployment or shadow test) is a way to try an AI system on real production traffic without letting its outputs reach anyone. The new system receives the same inputs as the one in service and works on them in parallel; whatever is in service still makes every decision the users see. The new system's outputs are recorded, and compared afterwards with what was actually done. Only when the comparison is good enough is the new system promoted to make decisions itself.

- **Why on real traffic.** Test sets and staging environments are built from what the team thought of. Production has the requests nobody thought of, in the proportions they really come in. Shadow mode measures the system on those, before any user depends on it.
- **The baseline.** What the shadow system is compared with is whatever handles the traffic today: usually the model in service, which the new one is meant to replace. When there is no model yet, as when an AI starts taking over work people do, the baseline is the people.
- **Agents that act.** For an AI that takes actions (refunds, cancellations, changes to records), shadow mode also blocks the side effects: the actions it means to take are checked and recorded, not made.
- **Where it sits in a rollout.** After offline evaluation (does it work on known cases?) and before the system serves anyone: shadow mode shows whether it works on real traffic, then a gradual rollout (to some users, or with a person approving its output) shows how it does when its output is used.
- **What it doesn't show.** How users react to the output, since they never see it; and the cost of being wrong in production. A shadow system also costs as much to run as a live one, while the work is still done by whatever is in service.

Further reading: [Shadow mode deployments](https://nlathia.github.io/2020/07/Shadow-mode-deployments.html) (Neal Lathia), [Deploying machine learning applications in shadow mode](https://christophergs.com/machine%20learning/2019/03/30/deploying-machine-learning-applications-in-shadow-mode/) (Christopher Samiullah), and [Shadow tests](https://docs.aws.amazon.com/sagemaker/latest/dg/shadow-tests.html) in Amazon SageMaker.

## 2. Shadow mode in SolveStar

SolveStar has no AI in service before a store starts with it, so its baseline is the store's support team. The team answers its customers as it would without SolveStar, while the AI processes the same conversations in the background: it reads each customer message, looks up the customer's orders, and decides what to reply and what to do (a refund, say), but its replies are recorded instead of sent, and its actions are recorded instead of made. When a staff member has answered the customer, they record what they did, and SolveStar compares it with what the AI would have done. Over a few weeks, the shadow report shows, for each kind of request, how often the AI would have done what the team did. That figure is the evidence for letting the AI answer that kind of request itself.

### 2.1 Words used in this guide

| Word | What it means here |
|---|---|
| **Store** | An online shop that uses SolveStar for its customer support, such as Eastwind Outdoor. Each store has its own settings. |
| **Customer** | Someone who writes to the store: in the chat window on the store's website, or by email. |
| **Support team, staff member** | The store's own people who answer customers. They work in SolveStar's **console**, a website for the store's staff, as **agents** (answer customers), **supervisors** (also read reports) or **admins** (also change the store's settings). |
| **Triage** | The first step for every customer message. SolveStar's server gives the message, with the conversation so far, to a small, fast AI model, which labels it: what it's about (its intent), how risky it is (a threat of a chargeback, say), and whether the customer asked for a person. Triage only labels: it doesn't answer. |
| **Intent** | What a message is about, as triage labels it: one of the nine kinds of request below. |
| **Stage** | A store's setting for an intent that says who answers conversations about it: the AI (`production`), the team with the AI in the background (`shadow`), or the team alone (`off`). |
| **Hand-over** | The AI passing a conversation to the support team (when the customer asks for a person, or the AI can't or shouldn't answer it). The conversation then appears in the console's **Escalations** list, and a ticket is opened in the store's helpdesk. |

The nine intents:

| Intent | In the console | A customer asking about |
|---|---|---|
| `order_status` | Order status | Where an order is, when it will arrive, tracking |
| `shipping_delivery` | Shipping delivery | Shipping options, costs and times; delayed or lost packages |
| `returns_refunds` | Returns refunds | Returning items, the return policy, refunds |
| `damaged_defective` | Damaged defective | An item that arrived damaged, broken or faulty, or the wrong item |
| `warranty` | Warranty | Warranty cover and claims |
| `order_change_cancel` | Order change cancel | Changing or cancelling an order, or its address |
| `product_question` | Product question | Product details, sizing, care, choosing a product |
| `account` | Account | Their account, signing in, finding their orders |
| `other` | Other | Greetings, thanks, anything else |

## 3. What it's for in SolveStar

- **Deciding when the AI can answer.** Before the AI answers the customer queries with an intent, its agreement with the support team on the queries with that intent should reach the target (90%), and none of the actions it would have taken should be ones the store's policy forbids.
- **Finding what to fix first.** Each disagreement links to its conversation, with the AI's would-be replies beside the team's. They show where the store's help centre is missing an article, where its policy is too strict or too loose, or where the AI misreads a kind of request.
- **Checking a change on real conversations.** After a change to SolveStar that affects an intent (a new AI model, new instructions, a new policy), shadow mode measures it on the store's real customers without any of them seeing it.
- **No risk to customers or orders.** Nothing the AI writes reaches the customer, nothing it does reaches the store's systems, and its failed attempts (a wrong verification code, say) never lock a customer out.

What it costs: the team answers every conversation in shadow, and the AI's background processing costs as much in AI model calls as when it answers (about 1 cent a customer message).

## 4. The stages

A store's admins choose a stage for each intent, and a default stage for the intents they haven't set:

| Stage | Who answers the customer | What the AI does |
|---|---|---|
| `production` | The AI | Answers, and takes actions within the store's policy |
| `shadow` | The support team | Processes the conversation in the background; its replies and actions are recorded, never sent or made |
| `off` | The support team | Nothing after triage |

How SolveStar picks the stage for a message:

1. Triage labels the message with an intent, say "Returns refunds".
2. If the store's admins set a stage for that intent, that stage applies.
3. Otherwise the store's default stage applies (the "All conversations" setting).
4. If no default is set either, the stage is `production`. So a new store, with nothing set, has the AI answering everything.

Some messages need more care:

- **A greeting or a thanks** ("thanks, that's all") is labelled "Other". When the conversation was already about something specific, it keeps that intent: a thanks after a refund question still counts as "Returns refunds".
- **If triage fails** (its model doesn't answer), the conversation's earlier intent counts; on the conversation's first message, the default stage does.
- **A customer who asks for a person** goes to the team, whatever the stage.

And for whole conversations:

- **Once with the team, a conversation stays with the team,** whatever the stages say later. A change of stage applies to the next message of the conversations the AI is still answering, and to new conversations.
- **The chat window's greeting:** while no intent is in production (every intent, and the default, `off` or `shadow`), the chat window says "You're chatting with <store>'s support team" instead of saying the customer is chatting with an AI.
- **Chat and email** are treated alike.

## 5. How it works

What happens to a message in shadow:

1. **The customer writes:** asks a question, or answers one, in the chat window on the store's website, or by email.
2. **Triage** (§2.1) labels it with its intent, such as a refund request or a question about a product. SolveStar looks up that intent's stage (§4): here, `shadow`.
3. **The conversation goes to the support team,** as a hand-over does: a ticket in the store's helpdesk, and the conversation in the console's Escalations list. The customer is told "Thanks for your message. Someone from our support team will reply here shortly." (by email: "Thanks for your email. Someone from our support team will reply shortly.").
4. **In the background, the AI processes the message** as it would if it were answering: it searches the help centre, looks up the customer's orders, checks who the customer is, and decides on its reply and any action. This happens on SolveStar's background worker, one message at a time, in order. A few seconds later, the AI's reply is ready.
5. **Its actions are checked, then recorded, not made.** Each action the AI would take (a refund, a cancellation, an address change, a return) goes through the same checks as when the AI answers: that the customer is verified for that order, and what the store's policy decides (allow it, send it to a supervisor for approval, or deny it). The action and the policy's decision are recorded, and the store's systems are never called. If the AI would hand the conversation over, that is recorded too, without a ticket.
6. **Its reply is recorded, not sent.** The customer never sees it.
7. **A staff member answers the customer** in the console, and when they're done, **finishes** the conversation (§6), which compares what they did with what the AI would have done.

When the customer writes again, the AI processes the new message with the conversation as it really went: the customer's messages and the team's replies, not its own unsent drafts.

The AI's work is kept apart from the real conversation, in a hidden copy (its **twin**) with the AI's own verifications, codes and costs. Twins are never listed in the console or counted on the dashboard.

**Verifying the customer in shadow.** Before an action on an account, the AI usually emails the customer a one-time code to type back. In shadow, the code is recorded, never sent, so the customer can't type it. So that the AI's actions are still judged on the store's policy rather than refused for want of a code, an email address the AI sends a code to counts as verified. A side effect: an AI reply may say it's sending a code, then carry on as if the customer had entered it. The AI's failed verifications don't count toward the limits that lock a customer out.

## 6. What the team does

In the console's Escalations (`/console/<store>/escalations`), a conversation in shadow is listed like any other:

1. **Take over** the conversation and answer the customer as usual. What the AI would have written stays hidden from you until you finish, so it can't sway your answer. (While nobody has the conversation, it's hidden from every agent, since any of them may take it. Supervisors see it at any time, and so do other agents while a colleague has it.)
2. When you're done, fill in **Finish**:
   - **What it was about:** the intent, in your judgement.
   - **What you did:** answered with no change to an order; refunded; cancelled the order; changed the shipping address; started a return; or handed it on (to a colleague, a specialist, another team).
   - **Order**, for a change to an order, and **Amount ($)**, for a refund.
3. Click **Finish.** The conversation is closed as solved by the team, its helpdesk ticket is set to solved with a comment saying what you did, and the comparison appears on the page, with the AI's would-be replies.

The form only records what you did: make the change itself in the store's own systems, as you would without SolveStar. If a finished conversation is reopened and comes back to the team, finishing it again replaces the earlier record.

## 7. The comparison

Made once, when the staff member finishes the conversation:

| Compared | The AI's side | They agree when |
|---|---|---|
| **Intent** | The intent triage gave the conversation's latest message | The staff member chose the same intent |
| **Action** | The last action the AI would have taken that the policy allowed or sent for approval (one the policy would deny doesn't count) | Both made the same change to the same order (order numbers compared ignoring capitals and spaces), with a refund's amount within 5% of the staff member's; or neither changed anything |
| **Hand-over** | Whether the AI would have handed the conversation over, at any point | The AI would have handed it over and the staff member handed it on, or neither did |

The conversation **agrees** when all three do.

## 8. The shadow report and the metrics

**The shadow report** (`/console/<store>/shadow`, for supervisors and admins; the last 7 or 30 days):

- **Agreement by intent:** a row per intent (as the staff member chose it), with the conversations finished and the share that agreed on all three, on the intent, on the action and on the hand-over, and a row for all intents together. Agreement under the 90% target is in red.
- **Would-be actions the policy would have denied:** how many (the target is none), and each one, with the policy rules that denied it.
- **Disagreements:** each conversation that didn't agree, with what differed, linking to the conversation.

**Grafana** (the Agent quality dashboard, at the bottom):

- **Shadow mode: agreement by intent:** the share that agreed over the last 7 days.
- **Shadow mode: AI turns per hour by outcome:** the messages the AI processed in the background each hour: answered, or handed over.

Prometheus, which stores these figures for Grafana, doesn't count the first event of each kind after SolveStar's server starts, so the panels can be one conversation behind the report; the report has the exact figures.

## 9. Turning it on and off

Stages are set by the store's **admins** in the console:

1. Open the store's settings: `/console/<store>/settings` (locally http://localhost:3000/console/eastwind-outdoor/settings; on the demo https://demo.solvestar.appliedaieng.com/console/eastwind-outdoor/settings).
2. Under **Rollout stages**, each row has its own menu and **Save** button:
   - **All conversations (the default):** the store's default, for intents without a stage of their own.
   - A row per intent (Order status, Shipping delivery, Returns refunds, Damaged defective, Warranty, Order change cancel, Product question, Account, Other).
3. Choose, and click that row's **Save**:

| To | Choose |
|---|---|
| Put an intent in shadow | "Shadow: the team answers, the AI's replies are recorded" |
| Let the AI answer an intent | "Production: the AI answers" |
| Send an intent to the team, with no AI at all | "Off: the team answers" |
| Make an intent follow the default again | "Store default (…)" |
| Put the whole store in shadow | The default row: "Shadow: …" (intents with their own stage keep it) |

Each change applies from the next message, shows who set it and when, and is recorded in the audit log (`rollout.stage_changed`, with the stage before and after). Stages are kept in each environment's database: setting one on staging doesn't change production.

Taking an intent out of shadow ("Production" or "Off") doesn't move conversations already with the team: they stay with the team until finished. The AI's would-be replies to them stay, and finishing them still compares.

## 10. Using it

### 10.1 A store starting with SolveStar

A new store is in production for every intent, so set its stages before its customers can reach the chat window or the support email address:

1. **Before going live:** an admin sets **All conversations (the default)** to Shadow. The chat window then tells customers they're chatting with the support team.
2. **Every day:** the team answers and finishes each conversation in shadow (§6). Finishing every one matters: an unfinished conversation isn't in the report.
3. **Every week:** a supervisor reads the shadow report (30 days), opens each disagreement and each denied would-be action, and decides on the cause: a missing or unclear help-centre article, a policy rule, or the AI itself. Fixes to the help centre or the policy apply straight away; a fix to SolveStar is an update (§10.2).
4. **Promote an intent** (let the AI answer it) when, over the last 30 days:
   - its agreement (on intent, action and hand-over together, §7) is at least 90%,
   - none of the AI's would-be actions was one the policy would deny,
   - and enough of its conversations were finished to trust the figure (we suggest at least 50; the report doesn't enforce a number).

   An admin sets that intent's row to Production. Start with the intents where the AI only gives information (Order status, Shipping delivery, Product question), then those where it changes orders (Returns refunds, Order change cancel), whose actions the store's policy limits too.
5. **After promoting:** watch the store's Dashboard in the console (how many conversations the AI hands over, and how many it resolves) and Grafana for a week. If it goes wrong, set the intent back to Shadow (to keep measuring) or Off (the team answers, and the AI isn't used).
6. **When every intent is in production:** set the default to Production and each intent back to "Store default (production)", so every intent follows the default again.

### 10.2 An update to SolveStar

Updates that change what the AI says or does for some intents: new instructions for the AI (its prompt), a different AI model, new or changed tools (what the AI can look up or do), or a big change to the store's policy or help centre.

1. **Before deploying, run the evals** on the change. The evals are SolveStar's test conversations with known right answers, run against the real AI models: `make eval` (about $1.30), or compared with the last run, `make eval COMPARE=evals/reports/<run>/results.json`. A change that fails their pass mark isn't deployed.
2. **A small change that passes:** deploy to staging, then production, as usual, and watch the dashboard and Grafana.
3. **A change with more risk for some intents** (a new AI model for refunds, new rules for cancellations):
   1. On production, an admin sets the intents the change touches to Shadow, before the change is deployed.
   2. Deploy the change.
   3. Keep the intents in shadow until the report's **7 days** view, once it covers only conversations after the change, meets the same bar as when they were promoted (§10.1, step 4).
   4. Set them back to Production.

   While they're in shadow, the team answers those intents' customers.
4. **If something goes wrong after an update:** set the intents concerned to Shadow or Off. That applies to the next message, without a deploy; then undo or fix the change.

What shadow mode can't do yet: compare the new version of the AI with the old one side by side. It compares the AI with the team, so it measures each version against the same baseline, one after the other. Two more stages are planned (item 5.2 of the implementation plan): `assist`, where the team approves each AI reply before it's sent, and `canary`, where the AI answers a share of an intent's conversations.

## 11. Troubleshooting

| What you see | Why, and what to do |
|---|---|
| A test conversation gets the team's reply although the intent is back in production | The chat window remembers its conversation for as long as the browser tab is open, and a conversation with the team stays with the team. Close the private window and open a new one. |
| "The AI is still working on the latest message." | The AI hasn't finished processing it in the background (a few seconds, longer when SolveStar's background worker is busy). Refresh. If the worker isn't running, the AI doesn't process conversations in shadow. |
| No Finish form | Only the staff member who has the conversation can finish it: click Take over first. Conversations that aren't in shadow are closed from the helpdesk. |
| No "The AI would have replied" boxes | They're hidden from whoever has the conversation, or may take it, until it's finished. Supervisors see them at any time. |
| "Shadow report is only for supervisors and admins" | It is: agents finish conversations, supervisors read the report. |
| Grafana's shadow panels show no data or 0 | Prometheus doesn't count the first event of each kind after SolveStar's server starts; the report has the exact figures. |

## 12. Where the code is

| What | Where |
|---|---|
| The stages, and which one applies | `apps/api/src/solvestar_api/rollout.py` (`Stages`) |
| Sending a conversation to the team, and the AI's turn in the background | `apps/api/src/solvestar_api/agent/agent.py` (`_to_team`, `shadow_turn`) |
| Recording would-be actions instead of making them | `apps/api/src/solvestar_api/agent/actions.py` (the `shadow` mode) |
| The AI's turns, one at a time, on the worker | `apps/worker/src/solvestar_worker/workflows.py` (`ShadowWorkflow`) |
| The comparison | `apps/api/src/solvestar_api/agent/agreement.py` |
| Finishing, the console's view, and the report | `apps/api/src/solvestar_api/console/routes.py`, `console/shadow_report.py` |
| The console pages | `apps/web/src/app/console/[store]/settings/`, `conversations/[id]/`, `shadow/` |
| The tables | `rollout_stages`; `conversations.shadow_of` (the twin); `shadow_messages`, `shadow_actions`, `shadow_outcomes` ([DATA_MODEL.md](DATA_MODEL.md)) |
