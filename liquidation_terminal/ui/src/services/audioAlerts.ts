let _liqAudioCtx: AudioContext | null = null;
let _liqAlertAudio: HTMLAudioElement | null = null;
let _lastSoundMs = 0;

export function ensureAudioCtx(): AudioContext | null {
  try {
    const Ctx = window.AudioContext || (window as any).webkitAudioContext;
    if (!Ctx) return null;
    if (!_liqAudioCtx) _liqAudioCtx = new Ctx();
    if (_liqAudioCtx.state === "suspended") _liqAudioCtx.resume().catch(() => {});
    return _liqAudioCtx;
  } catch {
    return null;
  }
}

export function ensureAlertAudio(): HTMLAudioElement | null {
  try {
    if (typeof Audio === "undefined") return null;
    if (!_liqAlertAudio) {
      _liqAlertAudio = new Audio("/assets/liq_alert.mp3");
      _liqAlertAudio.preload = "auto";
    }
    return _liqAlertAudio;
  } catch {
    return null;
  }
}

function playSynthFallback(side: "long" | "short", usd: number) {
  try {
    const ctx = ensureAudioCtx();
    if (!ctx) return;
    const now = ctx.currentTime;
    const baseFreq = side === "long" ? (usd >= 250000 ? 196 : 246.94) : (usd >= 250000 ? 659.25 : 523.25);
    const secondFreq = side === "long" ? baseFreq * 0.75 : baseFreq * 1.25;
    for (const [offset, freq, dur] of [[0, baseFreq, 0.14], [0.11, secondFreq, 0.22]] as const) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = side === "long" ? "triangle" : "sine";
      osc.frequency.setValueAtTime(freq, now + offset);
      gain.gain.setValueAtTime(0.0001, now + offset);
      gain.gain.exponentialRampToValueAtTime(0.18, now + offset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + offset);
      osc.stop(now + offset + dur + 0.02);
    }
  } catch {}
}

export function playBigLiqChime(side: "long" | "short", usd: number, soundEnabled: boolean, force = false) {
  if (!soundEnabled && !force) return;
  const nowMs = Date.now();
  if (!force && nowMs - _lastSoundMs < 2000) return;
  _lastSoundMs = nowMs;
  try {
    const audio = ensureAlertAudio();
    if (audio) {
      audio.volume = force || usd >= 250000 ? 1.0 : 0.85;
      try { audio.currentTime = 0; } catch {}
      const p = audio.play();
      if (p && typeof p.catch === "function") {
        p.catch(() => playSynthFallback(side, usd));
      }
      return;
    }
  } catch {}
  playSynthFallback(side, usd);
}

let _lastRadarSoundMs = 0;

export function playSweepRadarChime(
  kind: "warning" | "sweeping_now",
  side: "short" | "long",
  soundEnabled: boolean,
  force = false,
) {
  if (!soundEnabled && !force) return;
  const nowMs = Date.now();
  if (!force && nowMs - _lastRadarSoundMs < 4000) return;
  _lastRadarSoundMs = nowMs;
  try {
    const ctx = ensureAudioCtx();
    if (ctx) {
      const now = ctx.currentTime;
      const notes =
        kind === "sweeping_now"
          ? side === "short"
            ? [[0, 587.33, 0.13], [0.13, 783.99, 0.13], [0.26, 1046.5, 0.24]]
            : [[0, 440.0, 0.13], [0.13, 349.23, 0.13], [0.26, 261.63, 0.24]]
          : side === "short"
            ? [[0, 523.25, 0.14], [0.16, 659.25, 0.20]]
            : [[0, 392.0, 0.14], [0.16, 329.63, 0.20]];
      for (const [offset, freq, dur] of notes) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = kind === "sweeping_now" ? "sawtooth" : "sine";
        osc.frequency.setValueAtTime(freq, now + offset);
        gain.gain.setValueAtTime(0.0001, now + offset);
        gain.gain.exponentialRampToValueAtTime(kind === "sweeping_now" ? 0.19 : 0.14, now + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + offset);
        osc.stop(now + offset + dur + 0.02);
      }
      return;
    }
  } catch {}
  playBigLiqChime(side, 250000, soundEnabled, force);
}

export function notifyBrowserSweep(title: string, body: string) {
  try {
    if (typeof Notification !== "undefined" && Notification.permission === "granted") {
      new Notification(title, { body, tag: title });
    }
  } catch {}
}

let _lastBosSoundMs = 0;

export function playBosSignalChime(
  stage: "watch" | "confirm",
  side: "buy" | "sell",
  soundEnabled: boolean,
  force = false,
) {
  if (!soundEnabled && !force) return;
  const nowMs = Date.now();
  if (!force && nowMs - _lastBosSoundMs < 3500) return;
  _lastBosSoundMs = nowMs;
  try {
    const ctx = ensureAudioCtx();
    if (ctx) {
      const now = ctx.currentTime;
      const notes =
        stage === "confirm"
          ? side === "buy"
            ? [[0, 523.25, 0.12], [0.11, 659.25, 0.12], [0.22, 987.77, 0.24]]
            : [[0, 659.25, 0.12], [0.11, 493.88, 0.12], [0.22, 329.63, 0.24]]
          : side === "buy"
            ? [[0, 440.0, 0.11], [0.14, 587.33, 0.16]]
            : [[0, 523.25, 0.11], [0.14, 392.0, 0.16]];
      for (const [offset, freq, dur] of notes) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = stage === "confirm" ? "triangle" : "sine";
        osc.frequency.setValueAtTime(freq, now + offset);
        gain.gain.setValueAtTime(0.0001, now + offset);
        gain.gain.exponentialRampToValueAtTime(stage === "confirm" ? 0.2 : 0.13, now + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + offset);
        osc.stop(now + offset + dur + 0.02);
      }
      return;
    }
  } catch {}
  playSweepRadarChime(stage === "confirm" ? "sweeping_now" : "warning", side === "buy" ? "long" : "short", soundEnabled, force);
}

