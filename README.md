# Operator-guided voice AI agent on self-hosted LiveKit

A customer talks to an AI support agent in the browser. A hidden operator can listen, privately
guide the agent (whisper), or take over the call. After the call, a background worker checks the
transcript against two compliance rules. LiveKit is self-hosted and nothing uses LiveKit Cloud.

Covers Parts A to G and two stretch goals: **takeover** and **everything in `docker compose up`**.

## Setup

You need Docker with Compose v2, Chrome, and API keys for
[Deepgram](https://console.deepgram.com) (speech-to-text), [Groq](https://console.groq.com/keys)
(LLM) and [Cartesia](https://play.cartesia.ai/keys) (text-to-speech).

```bash
./scripts/init_env.sh     # creates .env with random LiveKit, database and app secrets
./scripts/set_keys.sh     # asks for the three provider keys with hidden input
docker compose up --build
```

| Page | URL |
|---|---|
| Customer | http://localhost:8000 |
| Operator | http://localhost:8000/operator.html (needs `OPERATOR_KEY` from `.env`) |
| API docs | http://localhost:8000/docs |

Use headphones. Use `localhost`, because browsers only allow the mic on HTTPS or localhost. To reset
the database, run `docker compose down -v`.

**macOS with Colima:** Colima's default SSH port forwarder does not carry UDP, so start it with
`colima start --cpu 4 --memory 4 --port-forwarder grpc`. If you installed Compose with Homebrew, use
`docker-compose`, or add `cliPluginsExtraDirs` to `~/.docker/config.json`.

**No audio?** See [Networking](#self-hosted-livekit-ports-and-config).

### Try it

1. Click **Call** on the customer page. Talk over the agent to interrupt it.
2. On the operator page, enter the key, find the call and click **Listen**.
3. Whisper "offer a 10% discount", then say something as the customer. The whisper goes from
   *waiting for the next reply* to *used*.
4. Click **Take over**, speak, then **Hand back to agent**.
5. Hang up. The compliance result appears on the customer page and in `GET /calls/{id}`.

To run both pages on one machine, use the **Mute mic** and **Mute sound** buttons. Muting the
customer's mic sends silence to the agent. Muting sound on the operator page stops you hearing the call
twice. During a takeover, the operator can also mute their mic.

## Architecture

```mermaid
flowchart LR
  C["Customer page"]
  O["Operator page"]
  subgraph compose["docker compose"]
    LK["LiveKit server (SFU)"]
    API["FastAPI"]
    AG["Agent worker<br/>VAD + turn detection"]
    W["Compliance worker"]
    DB[("Postgres<br/>data + job queue")]
  end
  P["Deepgram, Groq, Cartesia"]

  C <-->|"audio + transcripts"| LK
  O <-->|"hidden: listen + whisper<br/>visible: takeover mic"| LK
  LK <-->|"job dispatch, audio, data"| AG
  C -->|"REST"| API
  O -->|"REST + operator key"| API
  API -->|"create room + dispatch"| LK
  LK -->|"signed webhooks"| API
  AG -->|"config, lines, timings"| API
  API --> DB
  W <-->|"claim job, save results"| DB
  AG --> P
  W -->|"refund check"| P
```

| Folder | What it does |
|---|---|
| `backend/main.py` | API, call lifecycle, webhooks, internal API for the agent |
| `backend/tokens.py` | LiveKit permissions for each role (the security boundary) |
| `backend/compliance.py` | The two rules, with no database code |
| `backend/queue.py`, `worker.py` | Postgres job queue and its worker |
| `agent/main.py` | Voice pipeline, barge-in settings, operator commands |
| `agent/guidance.py`, `latency.py` | Whisper rules, speech guard and turn timing, with no LiveKit code |
| `shared/disclosure.py` | Accepted recording phrases |
| `db/`, `web/` | Schema and seed agent; plain JS pages |

**The agent has no database access.** It uses an internal API protected by a token, so only the API
and compliance worker depend on the schema.

### Starting a call

1. `POST /calls` saves the call, then sends LiveKit one `CreateRoom` request that also dispatches the
   agent named `support-agent`. The job metadata contains only the call ID.
2. LiveKit offers the job to a registered worker. The worker runs it in a separate process, fetches
   the config (including the system prompt) from the API, and joins the room.
3. The agent waits for that customer, then says the recording notice.

### Ending a call

The agent sends each line as it is spoken. At hangup it sends what is left, then calls `complete`,
which ends the call and queues the compliance job in **one transaction**. LiveKit's webhooks do the
same, with a 20-second delay, in case the agent crashed. Both paths are idempotent. The room is then
deleted, which also disconnects a hidden operator.

## API

| Endpoint | Purpose |
|---|---|
| `POST /agents`, `GET /agents/{id}` | Create or fetch an agent (name, system prompt, voice, model) |
| `GET /agents` | Names and IDs for the customer page, without prompts |
| `POST /calls` | Create the room, dispatch the agent, return a customer token |
| `GET /calls/{id}` | Status; after the call, the transcript, job status and results |
| `GET /calls` 🔒 | Active calls |
| `POST /calls/{id}/operator-token` 🔒 | Hidden listening token |
| `POST /calls/{id}/takeover-token` 🔒 | Visible token used only to speak |

🔒 needs the `X-Operator-Key` header. `voice` is a Cartesia voice ID. `model` is
`openai/gpt-oss-20b` or `openai/gpt-oss-120b`. `compliance` is `null` until the call ends, or if the
customer never joined.

## Self-hosted LiveKit: ports and config

The config is inline in `docker-compose.yml`, so its key pair comes from `.env` and not from git.

| Port | Used for | Why it is needed |
|---|---|---|
| **7880/TCP** | Signalling (WebSocket) and server API | Clients join here and exchange SDP and ICE candidates. Workers register here, and the API creates rooms here. In production this needs TLS (`wss://`). |
| **7881/TCP** | ICE over TCP | Media fallback for networks that block UDP. Lost packets hold up later ones, so delay is worse than with UDP. |
| **50000-50100/UDP** | WebRTC media (encrypted SRTP) and data channels | The normal path. Late audio is useless, so it is better to skip a lost packet than wait for it. This range suits a demo. LiveKit's sample config uses 50000-60000. |
| 8000/TCP | API and web pages | Not part of LiveKit. Only on 127.0.0.1. |

Postgres is not published. The LiveKit ports listen only on 127.0.0.1 by default.

| Setting | Why |
|---|---|
| `node_ip: 127.0.0.1` | The address offered to browsers. Without it, LiveKit offers its container IP, which the browser may not be able to reach. Signalling would work, but there would be no audio. |
| `advertise_internal_ip: true` | Also offers the container IP. The agent needs it, because inside its container 127.0.0.1 is the agent itself. |
| `use_external_ip: false` | No STUN lookup for a public IP. Turn this on for a cloud VM. |
| `webhook` | Reports joins and leaves. The API checks each signature. |

**There is no TURN server.** It is not needed on localhost, but production needs TURN over TLS on port
443 for networks that allow nothing else. If loopback media fails (Firefox can do this), set
`LIVEKIT_NODE_IP` to your LAN IP and `LIVEKIT_BIND_IP=0.0.0.0`. Keep opening the page on `localhost`.

## How the main parts work

### Barge-in and accurate history

The browser cancels echo. Silero VAD runs in the agent, and 250 ms of customer speech interrupts it.
LiveKit then clears the queued audio. Cartesia's word timestamps let it cut the saved message at the
last word played. The same shortened text goes to the LLM and the database.

Some Agents 1.9 defaults do not suit this project, so they are set explicitly:

| Setting | Why not the default |
|---|---|
| `aec_warmup_duration=None` | The default **ignores barge-in for the first 3 seconds** of agent speech. |
| `resume_false_interruption=False` | The default pauses, and can continue the old sentence. |
| `interruption.mode="vad"` | In dev mode, the default tries LiveKit's hosted model. |
| `TurnDetector(version="v1-mini")` | In dev mode, the default `v1` calls LiveKit Cloud. `v1-mini` runs locally. |
| `min_delay: 0.8` | At 0.3 s, turns could end before Deepgram sent the last sentence, which then became a second turn. See [Latency](#latency). |
| `record=False` | Session recording is set to on by default. |

### Operator privacy

Customers must not see the operator, or be able to act as one. LiveKit enforces this through tokens:

| | Customer | Operator (listening) | Operator (takeover) |
|---|---|---|---|
| Visible to others | Yes | **No** | Yes |
| Publish mic | Yes | No | Yes |
| Send data | **No** | Yes | No |
| Receive audio | Yes | Yes | No |

- **`hidden=True` is not enough.** LiveKit 1.13 leaves hidden participants off the list, but still
  includes them in `numParticipants`, **which the customer's browser receives**. The count skips
  "dependent" participants, so the operator token also uses `kind="agent"`. Using `egress` or
  `recorder` instead would mark the room as being recorded.
- **Customers cannot send fake whispers.** LiveKit removes the sender's identity from a hidden
  participant's data, so the agent cannot tell who sent a whisper. Instead, customer tokens cannot
  send data at all. As a second check, the agent rejects commands from any visible participant.
- **Whispers go only to the agent,** using reliable data with `destinationIdentities`, which LiveKit
  applies on the server. Replies go only to that operator.
- `GET /calls/{id}` never includes whispers or takeovers, because the customer page uses it.

`scripts/check_room_security.py` tests this on the running server, including the participant count.

### Whispers

A whisper is added as a system message to **a copy of the next LLM request**, so it never enters the
history. It is used up only when a reply that included it finishes. If that reply is interrupted,
the whisper stays for the next one. The prompt tells the agent not to reveal its guidance. As a
backup, each sentence is checked **before text-to-speech**, and one that mentions an operator or
being told what to say is dropped. If asked, the agent says it cannot discuss how calls are handled.
It does not deny that anyone is there. Whispers never allow a refund promise.

### Takeover

A hidden participant's tracks are not announced to the customer. To speak, the operator opens a
**second, visible connection** that only publishes a mic. The page asks for mic access, tells the
agent to stop, waits for confirmation, and then publishes. Customer lines are still transcribed and
kept in the agent's memory. The agent resumes on **Hand back**, if the takeover connection drops, or
if nobody joins within 15 seconds.

### Compliance

1. **Recording notice (no LLM).** An agent line with an accepted phrase must **finish** within 30.000
   seconds of LiveKit's `joined_at_ms` for the customer. Times are when audio played, not when text
   was generated. Only words that were played count. "Is **not** being recorded" and "**may** be
   recorded" do not match. If the greeting is cut off, the agent says the notice before its next reply.
2. **No refund promise (LLM).** Groq returns strict JSON, which Pydantic checks again. The model
   returns only a **line number**, and the API shows that line from our transcript, so the model
   cannot misquote it. Contradictory answers, invalid numbers and customer lines are rejected and
   retried. The transcript is sent as data, separate from the instructions.

**The queue is a Postgres table,** so the end of the call and its job are saved in one transaction.

| Problem | Protection |
|---|---|
| A call is queued twice | `call_id` is the job's primary key |
| Two workers take one job | `FOR UPDATE SKIP LOCKED` |
| A worker crashes | Its 90-second lease expires and the job can be claimed again |
| A slow worker returns after losing its job | Every claim sets a new `lease_token`, and a write needs the current one |
| A retry repeats a result | Primary key `(call_id, rule)` with an upsert |
| A check keeps failing | 4 attempts, with waits of 5, 10 and 20 seconds, then `failed` |

Each result is saved separately, so the recording result is available even if the LLM is down.

## Latency

Measured on 20 customer turns in four calls: the full stack on an 8 GB Apple M3 (Colima, 4 GB VM)
using cloud providers. `scripts/simulate_call.py` ran the calls from outside Docker, over UDP like a
browser, with macOS `say` as the customer's voice. All times are in **milliseconds**.

| Turn | Call | Speech end → STT final | STT final → LLM first token | LLM first token → TTS first audio | TTS first audio → published | **Total** | _Turn-detection wait (part of column 2)_ |
|---|---|---:|---:|---:|---:|---:|---:|
| 1 | `cf05972a` | 575 | 497 | 123 | 0 | 1196 | 238 |
| 2 | `cf05972a` | 498 | 687 | 159 | 0 | 1345 | 307 |
| 3 | `cf05972a` | 496 | 791 | 145 | 0 | 1432 | 310 |
| 4 | `cf05972a` | 498 | 775 | 124 | 0 | 1398 | 307 |
| 5 | `cf05972a` | 437 | 621 | 122 | 0 | 1181 | 366 |
| 6 | `56010cef` | 680 | 681 | 128 | 0 | 1489 | 132 |
| 7 | `56010cef` | 399 | 890 | 89 | 0 | 1379 | 406 |
| 8 | `56010cef` | 483 | 900 | 136 | 0 | 1520 | 326 |
| 9 | `56010cef` | 440 | 830 | 145 | 0 | 1415 | 366 |
| 10 | `56010cef` | 428 | 680 | 93 | 0 | 1202 | 377 |
| 11 | `fc8de151` | 550 | 811 | 124 | 0 | 1486 | 263 |
| 12 | `fc8de151` | 446 | 837 | 177 | 0 | 1460 | 360 |
| 13 | `fc8de151` | 453 | 611 | 133 | 0 | 1198 | 352 |
| 14 | `fc8de151` | 522 | 545 | 136 | 0 | 1203 | 286 |
| 15 | `fc8de151` | 456 | 783 | 236 | 1 | 1476 | 352 |
| 16 | `7979a364` | 505 | 755 | 114 | 0 | 1374 | 301 |
| 17 | `7979a364` | 475 | 876 | 183 | 0 | 1534 | 334 |
| 18 | `7979a364` | 476 | 808 | 132 | 0 | 1416 | 330 |
| 19 | `7979a364` | 537 | 669 | 118 | 0 | 1325 | 271 |
| 20 | `7979a364` | 451 | 646 | 117 | 0 | 1215 | 354 |
| **Median** | | 480 | 765 | 130 | 0 | 1388 | 328 |
| **p95** | | 575 | 890 | 183 | 0 | 1520 | 377 |

The first four columns add up to the total. The last column is part of column 2: the wait between
the final transcript and the start of the LLM request. All 33 turns measured before the `min_delay`
fix, described below, are left out.
Your numbers will vary with your network and providers. To make your own table:

```bash
docker compose exec api python -m scripts.latency_report [call_id ...]
```

- **Speech end** is VAD's estimate of when the customer stopped, not when it was detected.
- **Published** is when the first audio frame enters the agent's track. It does not include the
  network, jitter buffer or speakers, so customers wait a little longer than the total.
- Greetings and handback lines are not LLM replies, so they are not timed.

**Accuracy over speed.** With `min_delay` at 0.3 s, 22 of 33 turns had missing timings. In the two
calls inspected in detail, the turn had ended before the last sentence's final transcript arrived,
496 to 716 ms after speech ended. The late sentence became a second turn, and the first reply was
thrown away. The complete turns had a median of about 1.06 s, which hid the problem. At 0.8 s, all
20 turns were complete, and each thing the customer said was one turn. The wait before the LLM
starts is now 328 ms (median).

**What to improve first:**

1. **Faster final transcripts.** The speech-to-text stage (480 ms median) also forces the long
   `min_delay`. The Deepgram plugin can send `Finalize`, but does not declare the `manual_flush`
   support that would make LiveKit use it. Test that, or a speech-to-text model with built-in turn
   detection, and then lower `min_delay`.
2. **Preemptive generation.** Start the LLM before the turn is confirmed. It is off so that replies
   always use the latest whispers and the stages stay in order.
3. **LLM first token.** Try other models, regions and shorter prompts. The speech guard also waits
   for the first full sentence. Text-to-speech (130 ms) is the last thing to work on.

## Testing

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
./scripts/test.sh                                            # 59 tests, with a throwaway Postgres
docker compose exec api python -m scripts.check_room_security  # 12 live privacy checks
.venv/bin/python -m scripts.simulate_call --barge-after 1.7  # full call with real providers (macOS)
```

The simulated call records the agent audio **the caller received**, transcribes it separately, and
compares it with the saved interrupted line.

| What was tested | Result |
|---|---|
| Mid-sentence barge-in (6 calls) | Agent audio stopped 446 to 516 ms after the customer's audio started. This includes the 250 ms speech threshold and any silence at the start of the test clip. Saved text was within one word of what was heard. Calls that landed in a natural pause are not counted. |
| Whisper | Discount offered naturally, with no mention of an operator |
| 18-second takeover | Agent stayed silent, then resumed when the takeover connection dropped |
| Refund check, real model | 5 of 5 test cases correct, including "Yes, of course" and a prompt injection |
| Both pages in headless Chrome | Full call with a fake mic, over UDP |
| Agent killed mid-call | See below |

## Failures

| Failure | What happens |
|---|---|
| **Agent worker crashes** | **The customer hears silence.** In our test, LiveKit took about 21 s to remove the agent, and no new agent joined. The customer stayed connected. Saved lines were kept, and compliance finished after hangup. |
| Agent cannot start (missing key, for example) | The room is deleted and the call ends, so the customer is not left in silence. *Not tested.* |
| API is briefly down | The agent retries, and repeats are safe. If sending still fails, it does not mark the call complete, and the webhook ends it instead. |
| Compliance worker crashes | The lease expires, and another worker takes the job. *Tested at queue level.* |
| LiveKit restarts | The live call drops, because this single server keeps rooms in memory. *Not tested.* |

## Scaling compliance to uploaded recordings

Here the transcript already exists when the call ends, so a job is one phrase match and one LLM call,
and a Postgres queue is enough. A service that checks **uploaded recordings at 50,000 a day, with up
to 10,000 uploaded at once**, needs a different shape. The worker logic stays the same.

| Concern | Design |
|---|---|
| Uploads | Clients upload straight to object storage (S3) with presigned URLs, so the API never carries audio. The upload event creates the job. |
| Queue | SQS or RabbitMQ, fed from an **outbox table** so the database row and the message cannot disagree. After the last attempt, a job goes to a dead-letter queue. |
| Load | 50,000 a day is about **0.6 jobs a second** on average. The peak of 10,000 waits in the queue instead of being refused. To clear it in 30 minutes, you need about 5.6 jobs a second. If one job takes *T* seconds, that is about 5.6 × *T* jobs running at once. |
| Transcription | Batch speech-to-text with speaker labels and **word timestamps**. It is usually cheaper and more accurate than streaming. Word times let the 30-second rule use the exact word instead of the end of the line. This is normally the slowest and costliest step, and the provider's concurrency limit sets how fast the backlog clears. |
| Workers | Stateless and autoscaled on queue depth and the age of the oldest job. Transcription and rules run in separate pools, so a slow LLM does not hold up transcription. |
| No duplicates | As here: the job is keyed by the recording ID, results are upserted on *(recording, rule)*, and a lease or visibility timeout handles crashed workers. |
| Rules | Rules are configured per client. Deterministic checks run first, and an LLM with structured output is used only where judgment is needed. |
| Status | Stored in Postgres. Add a cache such as Redis only if status reads become heavy. |

## Known limitations and next steps

- **Crash recovery:** detect a lost agent quickly, dispatch a new one, and restore its history from
  the saved lines. A short recorded message could fill the gap.
- **The operator's speech is not transcribed** during a takeover. The refund rule covers the AI agent.
- **Barge-in starts on any speech,** so "mm-hmm" or background voices can stop the agent.
- **Interrupted text can be off by about one word,** because it depends on provider timestamps and
  does not include audio still in the customer's jitter buffer.
- **The speech guard is a short pattern list.** A reworded leak could get through, and an innocent
  sentence about a "tour operator" would be dropped.
- **Recording notice:** without word times, the rule uses the end of the line. It could fail a notice
  said early in a line that runs past 30 seconds, but it never passes a late one. Servers need
  synchronised clocks.
- **Very late lines:** if lines arrive after the 20-second fallback check has run, it is not repeated.
- **The app does not record calls,** although the agent says it does, because recording is optional
  in the brief. Before real use, add Egress or change the notice. Add consent and retention rules.
- **Security is for a demo.** Operators share one key. The agent and call endpoints have no login or
  rate limits, and a call ID is enough to read its transcript. Add user accounts, roles, an audit log
  and TLS.
- **Tested on one machine.** It has not been load-tested. Production needs several LiveKit servers
  with Redis, TURN/TLS, agent autoscaling based on load, draining before deploys, and provider
  fallbacks.
