let room = null;
let callId = null;
let timer = null;

const RULE_NAMES = {
  recording_disclosure: "Recording notice within 30 seconds",
  no_refund_promise: "No unauthorised refund promise",
};

function startTimer() {
  const started = Date.now();
  const tick = () => {
    const seconds = Math.floor((Date.now() - started) / 1000);
    const pad = (n) => String(n).padStart(2, "0");
    $("timer").textContent = `${pad(Math.floor(seconds / 60))}:${pad(seconds % 60)}`;
  };
  tick();
  $("timer").hidden = false;
  timer = setInterval(tick, 1000);
}

function stopTimer() {
  clearInterval(timer);
  timer = null;
}

async function loadAgents() {
  try {
    for (const agent of await request("/agents")) {
      $("agent").append(new Option(agent.name, agent.id));
    }
    $("call").disabled = $("agent").options.length === 0;
    setStatus($("call").disabled ? "No agents yet. Create one with POST /agents." : "Ready.");
  } catch (error) {
    setStatus(error.message, true);
  }
}

function showInCall(inCall) {
  $("call").hidden = inCall;
  $("hangup").hidden = !inCall;
  $("mic").hidden = $("sound").hidden = !inCall;
  if (inCall) showMicButton(false); // every call starts with the mic on
  $("agent").disabled = inCall;
}

async function startCall() {
  $("call").disabled = true;
  $("transcript").replaceChildren();
  $("result").hidden = true;
  $("timer").hidden = true;
  setPill("connecting", "Connecting");
  setStatus("Connecting…");

  const current = new LK.Room({
    audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  try {
    const call = await request("/calls", { method: "POST", body: { agent_id: $("agent").value } });
    room = current;
    callId = call.call_id;
    attachTranscript(current, $("transcript"));
    attachAudio(current);
    current.on(LK.RoomEvent.Reconnecting, () => setStatus("Connection lost. Reconnecting…"));
    current.on(LK.RoomEvent.Reconnected, () => setStatus("Connected."));
    current.on(LK.RoomEvent.Disconnected, () => onEnded(current, call.call_id));

    await current.connect(call.url, call.token);
    await current.startAudio();
    await current.localParticipant.setMicrophoneEnabled(true);
    showInCall(true);
    setPill("live", "Live");
    startTimer();
    setStatus("Connected. You can talk over the agent at any time.");
  } catch (error) {
    console.error(error);
    room = null;
    await current.disconnect();
    showInCall(false);
    setPill("idle", "Not connected");
    setStatus(`Could not start the call: ${error.message}`, true);
  } finally {
    $("call").disabled = false;
  }
}

function onEnded(endedRoom, endedCallId) {
  if (room !== endedRoom) return; // setup failed, or a newer call has started
  room = null;
  showInCall(false);
  stopTimer();
  setPill("idle", "Call ended");
  setStatus("Call ended.");
  showCompliance(endedCallId);
}

async function showCompliance(id) {
  $("result").hidden = false;
  $("rules").replaceChildren();
  setJob("waiting for the call to close");
  for (let i = 0; i < 90 && id === callId && !room; i++) {
    const call = await request(`/calls/${id}`).catch(() => null);
    const compliance = call?.compliance;
    if (compliance && id === callId && !room) {
      setJob(compliance.status);
      $("rules").replaceChildren(...compliance.results.map(ruleItem));
      if (compliance.status === "done" || compliance.status === "failed") return;
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

function setJob(status) {
  const tone = { done: "ok", failed: "fail" }[status] ?? "pending";
  $("job").className = `chip ${tone}`;
  $("job").textContent = status;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text; // never innerHTML: lines come from speech
  return node;
}

function ruleItem(result) {
  const item = element("li", "rule", "");
  item.append(
    element("span", `chip ${result.passed ? "ok" : "fail"}`, result.passed ? "PASS" : "FAIL"),
    element("strong", "", RULE_NAMES[result.rule] ?? result.rule),
  );
  const notes = [];
  if (result.details.finished_after_join_s !== undefined) {
    notes.push(`Said ${result.details.finished_after_join_s}s after the customer joined.`);
  }
  if (result.offending_line) notes.push(`Line: "${result.offending_line}"`);
  else if (result.details.reason) notes.push(result.details.reason);
  item.append(element("p", "", notes.join(" ")));
  return item;
}

// Mutes the published track, so the agent receives silence. Useful for talking off the record.
async function toggleMic() {
  if (!room) return;
  $("mic").disabled = true;
  try {
    const mute = room.localParticipant.isMicrophoneEnabled;
    await room.localParticipant.setMicrophoneEnabled(!mute);
    showMicButton(mute);
    setStatus(mute
      ? "Your microphone is muted. The agent cannot hear you."
      : "Connected. You can talk over the agent at any time.");
  } catch (error) {
    setStatus(`Could not change the microphone: ${error.message}`, true);
  } finally {
    $("mic").disabled = false;
  }
}

$("call").addEventListener("click", startCall);
$("mic").addEventListener("click", toggleMic);
$("sound").addEventListener("click", () => setSoundMuted(!soundMuted));
$("hangup").addEventListener("click", () => room?.disconnect());
loadAgents();
