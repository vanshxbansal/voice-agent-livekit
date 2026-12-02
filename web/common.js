// Shared by both pages.
const LK = window.LivekitClient;
const $ = (id) => document.getElementById(id);

async function request(path, { method = "GET", body, headers = {} } = {}) {
  const response = await fetch(path, {
    method,
    headers: { ...(body ? { "Content-Type": "application/json" } : {}), ...headers },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === "string" ? detail : `Request failed (${response.status})`);
  }
  return response.json();
}

// The coloured badge in the card header: idle, connecting, live or takeover.
function setPill(state, text) {
  $("pill").dataset.state = state;
  $("pill").textContent = text;
}

function setStatus(text, isError = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", isError);
}

// Agents publish transcripts as text streams. Each user update is a new stream with the same
// segment id and replaces the last one. An agent line is one stream that grows as it is spoken.
function attachTranscript(room, container) {
  const lines = new Map();
  room.registerTextStreamHandler("lk.transcription", async (reader, sender) => {
    const attributes = reader.info.attributes ?? {};
    const id = attributes["lk.segment_id"] ?? reader.info.id;
    const isUser = sender.identity.startsWith("customer-");

    let line = lines.get(id);
    if (!line) {
      const element = document.createElement("div");
      element.className = `line interim ${isUser ? "user" : "agent"}`;
      const label = document.createElement("b");
      label.textContent = isUser ? "Customer" : "Agent";
      const text = document.createElement("span");
      element.append(label, text);
      line = { element, text, stream: null };
      lines.set(id, line);
    }
    line.stream = reader; // a newer stream for this segment replaces an older one

    let content = "";
    try {
      for await (const chunk of reader) {
        content += chunk;
        if (line.stream !== reader) return;
        line.text.textContent = content; // never innerHTML: this is untrusted speech
        if (content.trim() && !line.element.isConnected) container.append(line.element);
        container.scrollTop = container.scrollHeight;
      }
    } catch (error) {
      console.warn("transcript stream ended early", error);
    }
    if (!isUser || attributes["lk.transcription_final"] === "true") {
      line.element.classList.remove("interim");
    }
  });
}

// The page's "Mute sound" button. Applies to every remote audio element, including ones
// attached later. It only silences this tab; the call itself is unaffected.
let soundMuted = false;

function setSoundMuted(muted) {
  soundMuted = muted;
  document.querySelectorAll("audio").forEach((element) => { element.muted = muted; });
  $("sound").setAttribute("aria-pressed", String(muted));
  $("sound").textContent = muted ? "Unmute sound" : "Mute sound";
}

function showMicButton(muted) {
  $("mic").setAttribute("aria-pressed", String(muted));
  $("mic").textContent = muted ? "Unmute mic" : "Mute mic";
}

function attachAudio(room, shouldPlay = () => true) {
  room.on(LK.RoomEvent.TrackSubscribed, (track, _publication, participant) => {
    if (track.kind !== LK.Track.Kind.Audio || !shouldPlay(participant)) return;
    const element = track.attach();
    element.muted = soundMuted;
    document.body.append(element);
  });
  room.on(LK.RoomEvent.TrackUnsubscribed, (track) => {
    track.detach().forEach((element) => element.remove());
  });
}
