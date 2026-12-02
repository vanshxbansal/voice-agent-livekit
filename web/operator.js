// Uses two connections. The hidden one listens and sends commands for the whole session. The
// visible "support" one exists only during a takeover, because LiveKit never announces a hidden
// participant's tracks to the customer.
const COMMAND_TOPIC = "operator.command";
const STATUS_TOPIC = "operator.status";
const STATUS_TEXT = { whisper_queued: "waiting for the next reply", whisper_used: "used" };

let listener = null; // { room, identity, callId }
let support = null; // the visible room during a takeover
let supportIdentity = null;
let supportMic = null; // your microphone track during a takeover
const whispers = new Map(); // id -> list item
const waiting = new Map(); // id -> resolve, for commands waiting for a reply

const operatorHeaders = () => ({ "X-Operator-Key": $("key").value });

async function findCalls(event) {
  event.preventDefault();
  try {
    const calls = await request("/calls", { headers: operatorHeaders() });
    $("calls").replaceChildren(...calls.map((call) => {
      const joined = new Date(call.customer_joined_at).toLocaleTimeString();
      return new Option(`${call.agent_name}, joined ${joined}`, call.id);
    }));
    $("calls").disabled = $("listen").disabled = calls.length === 0;
    setStatus(calls.length ? `${calls.length} active call(s).` : "No active calls.");
  } catch (error) {
    setStatus(error.message, true);
  }
}

function showListening(listening) {
  setPill(listening ? "live" : "idle", listening ? "Listening" : "Not listening");
  $("listen").hidden = listening;
  $("sound").hidden = !listening;
  $("leave").hidden = !listening;
  $("calls").disabled = listening;
  for (const id of ["text", "send", "takeover"]) $(id).disabled = !listening;
}

function showTakeover(active) {
  if (active) setPill("takeover", "You are live");
  else setPill(listener ? "live" : "idle", listener ? "Listening" : "Not listening");
  $("takeover-card").classList.toggle("live", active);
  $("takeover").hidden = active;
  $("mic").hidden = !active;
  if (active) showMicButton(false);
  $("handback").hidden = !active;
}

async function listen() {
  $("listen").disabled = true;
  const callId = $("calls").value;
  const room = new LK.Room();
  try {
    const auth = await request(`/calls/${callId}/operator-token`, {
      method: "POST", headers: operatorHeaders(),
    });
    attachTranscript(room, $("transcript"));
    attachAudio(room, (participant) => participant.identity !== supportIdentity); // not yourself
    room.on(LK.RoomEvent.DataReceived, onStatus);
    room.on(LK.RoomEvent.Disconnected, () => onListenerClosed(room));
    $("transcript").replaceChildren();
    $("whispers").replaceChildren();
    await room.connect(auth.url, auth.token);
    await room.startAudio();
    listener = { room, identity: auth.identity, callId };
    showListening(true);
    setStatus("Listening. The customer cannot see you.");
  } catch (error) {
    await room.disconnect();
    setStatus(`Could not join: ${error.message}`, true);
  } finally {
    $("listen").disabled = false;
  }
}

async function onListenerClosed(room) {
  if (listener?.room !== room) return;
  listener = null;
  await closeSupport();
  showListening(false);
  setStatus("Stopped listening.");
}

// Sent only to the agent. destinationIdentities is applied by the server, so the data never
// reaches the customer's browser.
async function sendCommand(command) {
  const agent = [...listener.room.remoteParticipants.values()].find((p) => p.isAgent);
  if (!agent) throw new Error("the agent is not in the call");
  const payload = { ...command, reply_to: listener.identity };
  await listener.room.localParticipant.publishData(
    new TextEncoder().encode(JSON.stringify(payload)),
    { reliable: true, topic: COMMAND_TOPIC, destinationIdentities: [agent.identity] },
  );
}

function onStatus(payload, participant, _kind, topic) {
  if (topic !== STATUS_TOPIC || !participant?.isAgent) return;
  const { status, id } = JSON.parse(new TextDecoder().decode(payload));
  if (status in STATUS_TEXT && whispers.has(id)) {
    const state = whispers.get(id).querySelector("em");
    state.textContent = STATUS_TEXT[status];
    state.className = `chip ${status === "whisper_used" ? "ok" : "pending"}`;
  } else if (status === "takeover_on") {
    waiting.get(id)?.();
  } else if (status === "takeover_off") {
    closeSupport();
    setStatus("The agent is back on the call. You are still listening.");
  }
}

async function sendWhisper(event) {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || !listener) return;

  const id = crypto.randomUUID();
  const item = document.createElement("li");
  const words = document.createElement("span");
  words.textContent = text;
  const state = document.createElement("em");
  state.className = "chip pending";
  state.textContent = "sending";
  item.append(words, state);
  whispers.set(id, item);
  $("whispers").append(item);
  try {
    await sendCommand({ type: "whisper", id, text });
    $("text").value = "";
  } catch (error) {
    state.className = "chip fail";
    state.textContent = `not sent (${error.message})`;
  }
}

async function takeOver() {
  $("takeover").disabled = true;
  let mic = null;
  const room = new LK.Room();
  try {
    // Ask for the mic first. Otherwise the agent could go silent while a prompt is open.
    mic = await LK.createLocalAudioTrack({ echoCancellation: true, noiseSuppression: true });
    const auth = await request(`/calls/${listener.callId}/takeover-token`, {
      method: "POST", headers: operatorHeaders(),
    });
    supportIdentity = auth.identity;

    // Wait until the agent has stopped, so two voices never overlap.
    const id = crypto.randomUUID();
    const confirmed = new Promise((resolve, reject) => {
      waiting.set(id, resolve);
      setTimeout(() => reject(new Error("the agent did not confirm")), 5000);
    }).finally(() => waiting.delete(id));
    await Promise.all([sendCommand({ type: "takeover", id }), confirmed]);

    support = room;
    room.on(LK.RoomEvent.Disconnected, () => { if (support === room) closeSupport(); });
    await room.connect(auth.url, auth.token);
    await room.localParticipant.publishTrack(mic, { source: LK.Track.Source.Microphone });
    supportMic = mic;
    showTakeover(true);
    setStatus("You are live. The customer can hear you.");
  } catch (error) {
    mic?.stop();
    await handBack();
    setStatus(`Takeover failed: ${error.message}`, true);
  } finally {
    $("takeover").disabled = !listener;
  }
}

async function closeSupport() {
  const room = support;
  support = null;
  supportMic = null;
  showTakeover(false);
  await room?.disconnect(); // also stops the mic
}

async function handBack() {
  await closeSupport(); // stop talking before the agent starts
  if (!listener) return;
  // The agent also resumes when the support connection leaves. If both arrive, it resumes once.
  await sendCommand({ type: "handback", id: crypto.randomUUID() }).catch(console.warn);
}

// Mutes your takeover microphone, so the customer hears silence until you unmute.
async function toggleMic() {
  if (!supportMic) return;
  $("mic").disabled = true;
  try {
    const mute = !supportMic.isMuted;
    await (mute ? supportMic.mute() : supportMic.unmute());
    showMicButton(mute);
    setStatus(mute
      ? "Your microphone is muted. The customer cannot hear you."
      : "You are live. The customer can hear you.");
  } finally {
    $("mic").disabled = false;
  }
}

$("find").addEventListener("submit", findCalls);
$("mic").addEventListener("click", toggleMic);
$("sound").addEventListener("click", () => setSoundMuted(!soundMuted));
$("listen").addEventListener("click", listen);
$("leave").addEventListener("click", () => listener?.room.disconnect());
$("whisper").addEventListener("submit", sendWhisper);
$("takeover").addEventListener("click", takeOver);
$("handback").addEventListener("click", handBack);
