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
