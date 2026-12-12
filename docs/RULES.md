# RULES: verified competition matrix (Gate 0)

Researched 2026-12-12 by four AI research agents (Claude Code; rules, Fetch.ai challenge, uAgents SDK, sponsors). Every
claim was re-opened by an adversarial verifier on the official page: **301 of 307 confirmed, 5 refuted, 1
unverifiable** (per domain: 64/65, 74/76, 84/84, 79/82). The refuted and unverifiable claims are corrected at the
end of this file. Quotes were captured through a summarising fetch tool (about 125 characters each), so spot-check
punctuation before quoting them publicly.
Official precedence: **challenge brief > Builder Rules > Terms** (merryshipmas.com/rules).

## Event and timing

| Item | Verified value | Source |
|---|---|---|
| Event | Merry Shipmas 2026, NERDCONF x Fetch.ai, 7-day global build | merryshipmas.com/rules |
| Build start | Sat 12 Dec 2026 **03:00 UTC** ("the sprint starts in the app") | merryshipmas.com/rules |
| London hub | Sat 12 Dec 2026, Imperial White City I-X, co-hosted by Fetch.ai (luma.com/287lbg3w) | merryshipmas.com/rules |
| Submission close | **Sun 20 Dec 2026 07:59 UTC** (= Sat 19 Dec 23:59 PT), through the event app; only the emailed receipt proves receipt | merryshipmas.com/terms |
| Judging | Mon 21 to Wed 23 Dec; scores lock Thu 24 Dec 12:00 UTC; results Fri 25 Dec 09:00 local | merryshipmas.com/rules |
| People's Choice | any ASI:One account: 3 votes, Sun 20 Dec 08:00 UTC to Wed 23 Dec 23:59 UTC; no self/teammate votes; no bought or automated votes | merryshipmas.com/rules |
| Team | 1-2 people, no lock (the Fetch.ai submission form says 1-4; the Builder Rules govern) | merryshipmas.com/rules |
| Prior work | "Build something new during the Event"; "If you start from earlier code, list it when you submit"; list prior work, tools, licences and AI tools | /terms, homepage |
| Licence / IP | team owns the project; NERDCONF gets a non-exclusive licence to host/show/demo; no open-source requirement by NERDCONF | /terms |

**FIXVERI status** (working name SHIPCHECK AI): the build started after 03:00 UTC on 12 Dec 2026 in an empty folder.
Prior material is limited to the team's planning directives (kept outside this repository, no source code). AI tools
used: Claude Code (Anthropic). Both are disclosed in `README.md` and `docs/SUBMISSION.md`.

## Scoring (two published rubrics)

* NERDCONF (event-wide, 100 points): **40** "How far did you move?" (also the tie-break), **20** "Does it work?" (the
  live link loads, core flows run, any claimed challenge proof passes checks), **20** "Do real people use it?" (verified
  outside users only; peer testers, builders and voters are excluded), **20** "Do I remember it?".
* Fetch.ai hackpack: Real-World Impact & Hireability 30%, Functionality & Technical 25%, Use of Fetch.ai Technology 20%,
  UX & Presentation 15%, Innovation 10%.
* Open question: no accessible page says which rubric decides the Fetch.ai 1st/2nd prizes. We optimise for both.

## Main challenge: Fetch.ai, "Get your agent hired" (USD 1,000 first / USD 500 second)

Mandatory (hackpack + /challenges):
1. Register at least one agent on **Agentverse**.
2. Implement the **Agent Chat Protocol (ACP)**.
3. Be **discoverable and directly usable through ASI:One**; the primary workflow completes entirely inside an ASI:One
   conversation **without a custom frontend**.
4. Solve a clearly defined real-world problem with **real task execution** (not just chat, not a thin API wrapper).
5. **Public GitHub repository** with source and run/test instructions; the README lists each agent's **name and
   address** and any extra resources needed (with links).
6. Agent README badges: `![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)` and
   `![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)`.
7. **Demo video, 3-5 minutes**, showing the agent's primary task inside ASI:One (this overrides the directive's
   90-120 s storyboard).
8. Required proof (/challenges): a verified `agent1q...` address on Agentverse, a **direct ASI:One handle URL**
   `https://asi1.ai/ai/<handle>` (never generic asi1.ai) and a **1-line example prompt**; at least one real task with
   an **immediate ChatAcknowledgement** and a **strict response time under 20 s**.
9. Submit through the regional **ASI:One submission agent (London)** with: project name, name, email, team size,
   write-up link, demo video URL, repo URL, Agentverse profile URLs and ASI:One shared-chat URLs; **and** through
   app.merryshipmas.com (pick "Fetch.ai: Get your agent hired").

Bonus (not required): Payment Protocol (monetisation), multi-agent collaboration, ASI Interactive Cards,
reliability (error handling, confirmations, recovery), real-world integrations, real-world viability.

Day-1 duty (llms-full.txt): "You must register your agent on Agentverse on Day 1", with "a private, stable
`AGENT_SEED` (so your `agent1q...` address never changes all week)", mailbox, `publish_manifest=True` and ACP.
A mailbox is the recommended route but **not** a hackpack requirement (any framework or connection type is allowed).

Before submitting, create the ASI:One shared chat URL: open the demo chat on asi1.ai, use the search icon in the
left sidebar, then "Under Current chat, click Share chat". No separate deadline is published for the Fetch.ai
submission agent; the Fetch.ai Luma event ends 2026-12-19T21:00, so we submit there well before that.

Fetch.ai offer (hackpack): one month free of ASI:One Pro and Agentverse Premium (codes are in the event hackpack).

## London hub (Sat 12 Dec, 10:00-18:00 GMT, Imperial White City I-X)

The host playbook (host guidance, not Official Rules) adds a same-day **London Local Winner (USD 200)** for checked-in
London teams: Luma check-in at the door plus the hub's rotating code in the app; feedback-and-fix round at 15:00;
**on-site Submit before 16:00 London time**; judging at 16:00; finalist demos from live URLs at 17:00 (no decks).
The global deadline (Sun 20 Dec 07:59 UTC) is unchanged; 18:00 only closes the room.

## Event-wide gates

* Every project needs its **own live public URL** that people can open with no password wall.
* **Feedback 2/2/1 gate** (unlocks Submit): give 2 notes (at least 45 s each, through the app tester link, not your own
  team), receive 2 notes on a working v1, ship 1 change tied to feedback. **This needs a human in the event app.**
* Real Users Counter (event app snippet or server-side HMAC ingest; the key comes from the app) feeds the 20-point
  real-users criterion.

## Optional Power-Ups (choose up to 2)

| Power-Up | Prize | Qualifying proof (verified) | Status for FIXVERI |
|---|---|---|---|
| Nebius, "Run it on open models" | USD 1,000 / 500 Token Factory credits | real user-facing hot path; public repo with server-side calls to `https://api.tokenfactory.nebius.com/v1` and `NEBIUS_MODEL_ID` from env; live, non-hardcoded badge with model, latency in ms and tokens/s; real token usage on Token Factory. No voucher: the builder pays, and onboarding needs a card. 7 models retire on 2026-12-21 (during judging) | PLANNED: not used in this build (needs a Token Factory key) |
| Luxor Agent Cloud, "Give your agent a computer" | USD 400 | "a public repo or live link that shows real Luxor Sandbox execution inside your product"; paid, USD 100 credit after adding a card, restricted network until a purchase | CANDIDATE: not used in this build (needs a paid account) |
| Shelled AI, "Build with Shelled" | USD 700 | proof of real Shelled-built work (share link, commit or screenshot) plus 3 private feedback notes; honest use only | CANDIDATE: not used in this build |

Lovable, OpenAI and Founder Institute are sponsors, not Power-Ups. The Founder Institute mentorship goes to one submitted
project chosen by the judge.

## Corrections from the adversarial verification

* Refuted: "in every official example the acknowledgement is the first action". Some examples log or store state
  first. FIXVERI acknowledges first anyway (stricter), except while that user's replies wait for a retry after
  ASI:One refused one: then the acknowledgement is skipped, because it would take the slot the waiting reply needs.
* Refuted in part: Luxor appears in the Builder Rules and prize table, but not on the homepage or the /challenges brief.
* Unverifiable inference: links and keys must keep working through 24 Dec 12:00 UTC. This follows from the judging
  window, so we keep everything live until results day.
* Refuted: "ACP must be reachable through an Agentverse mailbox". The hackpack allows any framework, and mailbox,
  proxy or custom connections are all valid. We use a mailbox because it needs no inbound port.
* Refuted: the Fetch.ai submission document's title. It is "Merry Shipmas Submission Process"; the quoted
  instruction to register through the ASI:One Submission Agent is verbatim.
* Refuted in part: "where to list prior work is not stated". The homepage FAQ says to list earlier code "when you
  submit"; where to list tools, licences and AI tools is still unstated, so we list all of them in the README and
  in the submission.
