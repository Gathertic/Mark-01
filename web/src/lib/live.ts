// Gemini Live voice client.
//
// Mic -> PCM16 16 kHz -> /ws/live (backend proxy, key stays server-side)
//      -> Gemini Live -> PCM16 24 kHz -> gapless WebAudio playback.
// Barge-in: server "live_interrupted" stops playback immediately.
// Transcripts land in the Dialogue panel as silent chat entries (silent so
// the App TTS effect does not re-speak them — Gemini already spoke them).
import { useStore, nextId } from "./store";

const IN_RATE = 16000;
const OUT_RATE = 24000;

function b64FromInt16(buf: Int16Array): string {
  const bytes = new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength);
  let bin = "";
  const CH = 0x8000;
  for (let i = 0; i < bytes.length; i += CH) {
    bin += String.fromCharCode(...bytes.subarray(i, i + CH));
  }
  return btoa(bin);
}

function int16FromB64(b64: string): Int16Array {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Int16Array(bytes.buffer, 0, Math.floor(bytes.byteLength / 2));
}

/** Linear-resample float samples to 16 kHz PCM16. */
export function downsampleToPcm16(input: Float32Array, fromRate: number): Int16Array {
  const ratio = fromRate / IN_RATE;
  const outLen = Math.floor(input.length / ratio);
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const i0 = Math.floor(pos);
    const i1 = Math.min(i0 + 1, input.length - 1);
    const frac = pos - i0;
    const v = input[i0] * (1 - frac) + input[i1] * frac;
    out[i] = Math.max(-32768, Math.min(32767, Math.round(v * 32767)));
  }
  return out;
}

class LiveVoice {
  private ws: WebSocket | null = null;
  private stream: MediaStream | null = null;
  private inCtx: AudioContext | null = null;
  private outCtx: AudioContext | null = null;
  private processor: ScriptProcessorNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private playHead = 0;
  private sources = new Set<AudioBufferSourceNode>();
  private userEntryId: string | null = null;
  private asstEntryId: string | null = null;
  private userText = "";
  private pendingOff = false;
  private offTimer: number | null = null;
  private confirmIds = new Set<string>();
  private wakeRec: any = null;
  private clickRetryArmed = false;
  active = false;
  standby = false;

  private setStatus(status: string, mode: "dormant" | "armed" | "speaking") {
    const st = useStore.getState();
    st.setMicStatus(status);
    st.setMicMode(mode);
    st.setOrb(mode === "speaking" ? "speaking" : mode === "armed" ? "listening" : "idle");
  }

  async start(): Promise<void> {
    if (this.active) return;
    const st = useStore.getState();
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch {
      this.setStatus("Mic allow karo — kahin bhi click karo, JARVIS khud start hoga", "dormant");
      if (!this.clickRetryArmed) {
        this.clickRetryArmed = true;
        const retry = () => {
          window.removeEventListener("pointerdown", retry);
          this.clickRetryArmed = false;
          void this.start();
        };
        window.addEventListener("pointerdown", retry);
      }
      return;
    }
    this.standby = false;
    this.stopWakeListener();
    const proto = location.protocol === "https:" ? "wss" : "ws";
    this.ws = new WebSocket(`${proto}://${location.host}/ws/live`);
    this.active = true;
    st.setMicEnabled(true);
    this.setStatus("LIVE connecting…", "armed");

    this.ws.onmessage = (ev) => this.onMessage(ev);
    this.ws.onclose = () => { if (this.active) this.stop("LIVE band ho gaya — mic dabakar dobara jodo"); };
    this.ws.onerror = () => { /* onclose follows */ };

    // Capture: ScriptProcessor (widely supported; worklet adds a served
    // module file the static bundle would need to ship separately).
    this.inCtx = new AudioContext();
    await this.inCtx.resume();
    this.source = this.inCtx.createMediaStreamSource(this.stream);
    this.processor = this.inCtx.createScriptProcessor(4096, 1, 1);
    const inRate = this.inCtx.sampleRate;
    this.processor.onaudioprocess = (e) => {
      if (!this.active || this.ws?.readyState !== WebSocket.OPEN) return;
      const pcm = downsampleToPcm16(e.inputBuffer.getChannelData(0), inRate);
      if (pcm.length) this.ws.send(JSON.stringify({ type: "audio", data: b64FromInt16(pcm) }));
    };
    this.source.connect(this.processor);
    this.processor.connect(this.inCtx.destination);

    this.outCtx = new AudioContext({ sampleRate: OUT_RATE });
    await this.outCtx.resume();
    this.playHead = 0;
  }

  private onMessage(ev: MessageEvent) {
    let msg: any;
    try { msg = JSON.parse(ev.data); } catch { return; }
    const st = useStore.getState();
    switch (msg.type) {
      case "live_ready":
        this.setStatus("LIVE listening — bolo, sir", "armed");
        break;
      case "live_audio":
        this.playChunk(msg.data);
        break;
      case "live_interrupted":
        this.stopPlayback();
        this.setStatus("LIVE listening — bolo, sir", "armed");
        break;
      case "live_transcript": {
        if (msg.role === "user") {
          this.userText += msg.text;
          if (!this.userEntryId) {
            this.userEntryId = nextId();
            st.pushChat({ id: this.userEntryId, role: "user", text: msg.text, ts: Date.now(), streaming: true, silent: true });
          } else st.appendChatText(this.userEntryId, msg.text);
        } else {
          if (this.userEntryId) { st.finalizeChat(this.userEntryId); this.userEntryId = null; }
          if (!this.asstEntryId) {
            this.asstEntryId = nextId();
            st.pushChat({ id: this.asstEntryId, role: "assistant", text: msg.text, ts: Date.now(), streaming: true, silent: true });
          } else st.appendChatText(this.asstEntryId, msg.text);
        }
        break;
      }
      case "live_turn_complete": {
        const said = this.userText.toLowerCase();
        this.userText = "";
        if (this.pendingOff) { this.powerOff(); break; }
        // Backup if the model didn't call system_power itself.
        if (/(off ho jao|system off|band ho jao|so jao|mic band)/.test(said)) {
          this.powerOff();
          break;
        }
        if (this.userEntryId) { st.finalizeChat(this.userEntryId); this.userEntryId = null; }
        if (this.asstEntryId) { st.finalizeChat(this.asstEntryId); this.asstEntryId = null; }
        if (this.sources.size === 0) this.setStatus("LIVE listening — bolo, sir", "armed");
        break;
      }
      case "live_power":
        // Voice said "off ho jao" — let the goodbye finish, then standby.
        this.pendingOff = true;
        this.offTimer = window.setTimeout(() => this.powerOff(), 7000);
        break;
      case "tool_proposed":
        st.pushTool({ id: nextId(), tool: msg.tool, permission: msg.permission, preview: msg.preview, args: msg.args || {}, status: "proposed", ts: Date.now() });
        break;
      case "task_start": {
        const toolName = (msg.text || "").split(":")[0].trim();
        const target = useStore.getState().tools.slice().reverse().find((t) => t.tool === toolName && t.status === "proposed");
        if (target) st.updateTool(target.id, { status: "running", preview: msg.text });
        else st.pushTool({ id: nextId(), tool: toolName, permission: "safe", preview: msg.text, args: {}, status: "running", ts: Date.now() });
        this.setStatus(`Kar raha hoon, sir — ${toolName}`, "speaking");
        break;
      }
      case "task_progress":
        st.pushChat({ id: nextId(), role: "info", text: msg.text || "", ts: Date.now(), silent: true });
        break;
      case "task_end": {
        const target = useStore.getState().tools.slice().reverse().find((t) => t.status === "running");
        if (target) st.updateTool(target.id, { status: msg.ok ? "ok" : "fail" });
        break;
      }
      case "tool_result": {
        const target = useStore.getState().tools.slice().reverse().find((t) => t.tool === msg.tool && (t.status === "running" || t.status === "proposed"));
        if (target) st.updateTool(target.id, { status: msg.ok ? "ok" : "fail", result: msg.text, duration_s: msg.duration_s });
        break;
      }
      case "media": {
        const items = Array.isArray(msg.items) ? msg.items : [];
        const card: any = { id: nextId(), kind: msg.kind || "search", items, summary: msg.summary || "", tool: msg.tool, query: msg.args?.query || msg.args?.url, ts: Date.now(), expanded: msg.kind === "page" ? 0 : null };
        if (msg.kind === "galaxy") card.galaxy = { nodes: items, clusters: msg.clusters || [] };
        st.pushMedia(card);
        break;
      }
      case "confirm_request":
        this.confirmIds.add(msg.id);
        st.pushConfirm({ id: msg.id, tool: msg.tool, permission: msg.permission, preview: msg.preview, args: msg.args || {} });
        break;
      case "info":
        if (msg.text) st.pushChat({ id: nextId(), role: "info", text: msg.text, ts: Date.now(), silent: true });
        break;
      case "error":
        if (msg.text) st.pushChat({ id: nextId(), role: "error", text: msg.text, ts: Date.now(), silent: true });
        break;
      case "live_error":
        st.pushChat({ id: nextId(), role: "error", text: msg.text || "Gemini Live error", ts: Date.now(), silent: true });
        this.stop("");
        break;
      case "live_closed":
        if (msg.text) st.pushChat({ id: nextId(), role: "info", text: msg.text, ts: Date.now(), silent: true });
        this.stop("");
        break;
    }
  }

  private playChunk(b64: string) {
    if (!this.outCtx) return;
    const pcm = int16FromB64(b64);
    if (!pcm.length) return;
    const buf = this.outCtx.createBuffer(1, pcm.length, OUT_RATE);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
    const src = this.outCtx.createBufferSource();
    src.buffer = buf;
    src.connect(this.outCtx.destination);
    const now = this.outCtx.currentTime;
    if (this.playHead < now + 0.02) this.playHead = now + 0.02;
    src.start(this.playHead);
    this.playHead += buf.duration;
    this.sources.add(src);
    this.setStatus("LIVE speaking — beech mein bol sakte ho", "speaking");
    src.onended = () => {
      this.sources.delete(src);
      if (this.active && this.sources.size === 0) {
        this.setStatus("LIVE listening — bolo, sir", "armed");
      }
    };
  }

  private stopPlayback() {
    for (const s of this.sources) { try { s.stop(); } catch { /* already stopped */ } }
    this.sources.clear();
    this.playHead = 0;
  }

  /** ConfirmModal routes here when the request came over the Live socket. */
  confirm(id: string, approved: boolean): boolean {
    if (!this.confirmIds.has(id)) return false;
    this.confirmIds.delete(id);
    try { this.ws?.send(JSON.stringify({ type: "confirm", id, approved })); } catch { /* noop */ }
    return true;
  }

  /** Voice "off ho jao": session band, mic off, wake-word standby. */
  powerOff(): void {
    if (this.offTimer) { clearTimeout(this.offTimer); this.offTimer = null; }
    this.pendingOff = false;
    this.stop("Standby — 'Hey Jarvis' ya 'on ho jao' bolo");
    this.standby = true;
    this.startWakeListener();
  }

  private startWakeListener(): void {
    const SR = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
    if (!SR) {
      this.setStatus("Standby — mic button dabakar on karo (wake-word is browser mein nahi hai)", "dormant");
      return;
    }
    try {
      const rec = new SR();
      rec.continuous = true;
      rec.interimResults = true;
      rec.lang = "hi-IN";
      rec.onresult = (e: any) => {
        let text = "";
        for (const r of e.results) text += r[0]?.transcript || "";
        if (/(hey jarvis|on ho jao|jaag jao|jarvis on)/i.test(text)) {
          this.stopWakeListener();
          void this.start();
        }
      };
      rec.onend = () => { if (this.standby && this.wakeRec === rec) { try { rec.start(); } catch { /* noop */ } } };
      rec.onerror = () => { /* onend restarts */ };
      this.wakeRec = rec;
      rec.start();
    } catch { /* wake listener is best-effort */ }
  }

  private stopWakeListener(): void {
    const rec = this.wakeRec;
    this.wakeRec = null;
    if (rec) { rec.onend = null; try { rec.stop(); } catch { /* noop */ } }
  }

  stop(status = ""): void {
    if (!this.active && !this.ws) return;
    this.active = false;
    try { this.ws?.send(JSON.stringify({ type: "stop" })); } catch { /* noop */ }
    try { this.ws?.close(); } catch { /* noop */ }
    this.ws = null;
    this.stopPlayback();
    this.processor?.disconnect();
    this.source?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    void this.inCtx?.close().catch(() => undefined);
    void this.outCtx?.close().catch(() => undefined);
    this.processor = this.source = null;
    this.stream = this.inCtx = this.outCtx = null;
    this.userEntryId = this.asstEntryId = null;
    const st = useStore.getState();
    st.setMicEnabled(false);
    this.setStatus(status, "dormant");
  }
}

export const liveVoice = new LiveVoice();
