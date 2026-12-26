import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SAMPLE_RATE = 48000;
const DURATION = 40.0;
const TOTAL_SAMPLES = Math.floor(SAMPLE_RATE * DURATION);
const BPM = 104;
const BEAT = 60 / BPM;

const left = new Float32Array(TOTAL_SAMPLES);
const right = new Float32Array(TOTAL_SAMPLES);

let seed = 885522;
function rand() {
  seed = (seed * 1664525 + 1013904223) >>> 0;
  return (seed / 0xffffffff) * 2 - 1;
}

function hz(m) {
  return 440 * Math.pow(2, (m - 69) / 12);
}

function mix(startSec, durSec, fn) {
  const s = Math.max(0, Math.floor(startSec * SAMPLE_RATE));
  const e = Math.min(TOTAL_SAMPLES, Math.floor((startSec + durSec) * SAMPLE_RATE));
  for (let i = s; i < e; i++) {
    const t = (i - s) / SAMPLE_RATE;
    const [l, r] = fn(t, durSec);
    left[i] += l;
    right[i] += r;
  }
}

function addFeltChord(startSec, durSec, notes, gain = 0.13) {
  const freqs = notes.map(hz);
  mix(startSec, durSec + 1.1, (t) => {
    const atk = Math.min(1, t / 0.045);
    const body = Math.exp(-t * 0.45);
    const rel = t > durSec ? Math.exp(-(t - durSec) * 3.0) : 1;
    const env = atk * body * rel;
    let l = 0, r = 0;
    for (let k = 0; k < freqs.length; k++) {
      const f = freqs[k];
      const s = Math.sin(2 * Math.PI * f * t) * 0.84 +
                Math.sin(2 * Math.PI * f * 2 * t) * 0.13 * Math.exp(-t * 2.5) +
                Math.sin(2 * Math.PI * f * 3 * t) * 0.03 * Math.exp(-t * 8.0);
      const pan = (k / Math.max(1, freqs.length - 1)) * 0.5 - 0.25;
      l += s * (0.55 - pan);
      r += s * (0.55 + pan);
    }
    const sc = (gain * env) / freqs.length;
    return [l * sc, r * sc];
  });
}

function addWarmPulse(startSec, gain = 0.34) {
  mix(startSec, 0.32, (t) => {
    const phase = 2 * Math.PI * (46 * t + (68 / 30) * (1 - Math.exp(-t * 30)));
    const s = Math.sin(phase) * Math.exp(-t * 10.5) * gain;
    return [s, s];
  });
}

function addSoftSnap(startSec, gain = 0.14, pan = 0.08) {
  let lp = 0;
  mix(startSec, 0.11, (t) => {
    const n = rand();
    lp = lp * 0.58 + n * 0.42;
    const hp = n - lp * 0.75;
    const wood = Math.sin(2 * Math.PI * 1450 * t) * Math.exp(-t * 95) * 0.28;
    const s = (hp * 0.45 * Math.exp(-t * 52) + wood) * gain;
    return [s * (1 - pan), s * (1 + pan)];
  });
}

function addSubNote(startSec, durSec, midi, gain = 0.20) {
  const f = hz(midi);
  mix(startSec, durSec, (t) => {
    const atk = Math.min(1, t / 0.03);
    const rel = t > durSec - 0.1 ? Math.max(0, (durSec - t) / 0.1) : 1;
    const s = Math.sin(2 * Math.PI * f * t) * atk * rel * gain;
    return [s, s];
  });
}

function addSoftPluck(startSec, midi, gain = 0.085, pan = 0) {
  const f = hz(midi);
  mix(startSec, 0.55, (t) => {
    const env = Math.min(1, t / 0.01) * Math.exp(-t * 7.2);
    const s = (Math.sin(2 * Math.PI * f * t) * 0.85 + Math.sin(2 * Math.PI * f * 2 * t) * 0.12 * Math.exp(-t * 16)) * env * gain;
    return [s * (1 - pan * 0.4), s * (1 + pan * 0.4)];
  });
}

function addGentleSwell(startSec, dur = 0.55, gain = 0.11, dir = 1) {
  let lp = 0;
  mix(startSec, dur, (t) => {
    const p = t / dur;
    const bell = Math.sin(Math.PI * p);
    const n = rand();
    lp += (0.04 + 0.18 * bell) * (n - lp);
    const s = lp * bell * bell * gain;
    const pan = (p - 0.5) * 0.55 * dir;
    return [s * (1 - pan), s * (1 + pan)];
  });
}

function addSoftKey(startSec, gain = 0.075, pitch = 1.0) {
  mix(startSec, 0.035, (t) => {
    const th = Math.sin(2 * Math.PI * 225 * pitch * t) * Math.exp(-t * 165);
    const cl = Math.sin(2 * Math.PI * 2150 * pitch * t) * Math.exp(-t * 360) * 0.35;
    const s = (th * 0.7 + cl) * gain;
    return [s, s];
  });
}

function addMicPress(startSec, gain = 0.24) {
  mix(startSec, 0.14, (t) => {
    const thock = Math.sin(2 * Math.PI * (145 + 110 * Math.exp(-t * 60)) * t) * Math.exp(-t * 44) * 0.8;
    const ping = Math.sin(2 * Math.PI * hz(77) * t) * Math.exp(-t * 24) * 0.35;
    const s = (thock + ping) * gain;
    return [s, s];
  });
}

function addWarmChime(startSec, notes = [69, 72, 76, 81], gain = 0.095) {
  notes.forEach((m, i) => {
    const f = hz(m);
    const pan = (i - (notes.length - 1) / 2) * 0.25;
    mix(startSec + i * 0.07, 0.95, (t) => {
      const env = Math.min(1, t / 0.012) * Math.exp(-t * 3.8);
      const s = Math.sin(2 * Math.PI * f * t) * env * gain;
      return [s * (1 - pan), s * (1 + pan)];
    });
  });
}

// =========================================================================
// Section 1: Faster organic typing (0.0s - 5.2s)
// =========================================================================
addFeltChord(0.10, 2.5, [53, 57, 60, 64, 67], 0.125); // Fmaj9
addFeltChord(2.65, 2.5, [50, 57, 60, 64, 67], 0.12);  // Dm9
for (let i = 0; i < 18; i++) {
  addSoftKey(1.00 + i * 0.105, 0.07, 0.94 + (i % 4) * 0.035);
}

// =========================================================================
// Section 2: Title Pause (5.0s - 9.8s)
// =========================================================================
addGentleSwell(4.90, 0.55, 0.12, 1);
addWarmPulse(5.40, 0.38);
addWarmChime(5.45, [65, 69, 72, 76], 0.10);

const chords = [
  { root: 41, pad: [53, 57, 60, 64, 67], mel: [69, 72, 76, 79] }, // Fmaj9
  { root: 38, pad: [50, 57, 60, 64, 67], mel: [69, 72, 74, 76] }, // Dm9
  { root: 46, pad: [58, 62, 65, 69, 72], mel: [72, 74, 77, 81] }, // Bbmaj9
  { root: 48, pad: [55, 60, 62, 67, 71], mel: [71, 74, 76, 79] }, // C6/9
];

const startG = 5.4;
const endG = 34.2;
const beats = Math.floor((endG - startG) / BEAT);

for (let b = 0; b < beats; b++) {
  const t = startG + b * BEAT;
  const bar = Math.floor(b / 4);
  const bib = b % 4;
  const ch = chords[bar % chords.length];
  const quietMic = t > 12.05 && t < 15.35;

  if (!quietMic) {
    if (bib === 0 || bib === 2) addWarmPulse(t, 0.30);
    if (bib === 1 || bib === 3) addSoftSnap(t, 0.12, bib === 1 ? -0.1 : 0.1);
  } else if (bib === 0) {
    addWarmPulse(t, 0.19);
  }

  if (bib === 0) {
    addFeltChord(t, BEAT * 3.85, ch.pad, 0.12);
    addSubNote(t, BEAT * 3.7, ch.root, 0.19);
  }
  if (!quietMic && (bib === 1 || bib === 3)) {
    addSoftPluck(t + BEAT * 0.5, ch.mel[bib], 0.068, bib === 1 ? -0.35 : 0.35);
  }
}

// =========================================================================
// Section 3: Just speak -> Mic center -> Press -> Glide left -> Words -> Fillers merge (9.6s - 17.5s)
// =========================================================================
addGentleSwell(9.35, 0.55, 0.11, -1);
addSoftPluck(11.42, 74, 0.09, 0);          // Text morphs to centered Mic icon
addMicPress(12.10, 0.25);                  // Tactile mic press!
addGentleSwell(15.25, 0.45, 0.09, 1);      // Soft air swell as filler words smoothly merge out

// =========================================================================
// Section 4: Select raw sentence -> Press 1 (Clean) -> Press 2 (Improved) -> Press 3 (JSON) (17.5s - 34.2s)
// =========================================================================
addSoftPluck(17.55, 72, 0.085, -0.2);      // Selection sweep #1 starts across merged sentence
addMicPress(19.15, 0.22);                  // Simulated Press #1 (Ctrl+Alt+1 -> Clean)
addWarmChime(19.32, [69, 72, 76], 0.085);
addSoftPluck(22.85, 74, 0.075, -0.1);      // Selection sweep #2 across Clean sentence
addMicPress(23.60, 0.22);                  // Simulated Press #2 (Ctrl+Alt+2 -> Improved)
addWarmChime(23.78, [69, 74, 77], 0.09);
addSoftPluck(27.85, 76, 0.075, 0.1);       // Selection sweep #3 across Improved sentence
addMicPress(28.60, 0.22);                  // Simulated Press #3 (Ctrl+Alt+3 -> JSON)
addWarmChime(28.78, [72, 76, 81], 0.095);

// =========================================================================
// Section 5: Finale (34.2s - 40.0s)
// =========================================================================
addGentleSwell(33.85, 0.55, 0.11, -1);
addWarmPulse(34.20, 0.34);
addFeltChord(34.20, 4.6, [53, 57, 60, 64, 67, 72], 0.145);
addWarmChime(34.35, [69, 72, 76, 81, 84], 0.10);

// Limiter + smooth 1.4s outro fade
let peak = 0;
for (let i = 0; i < TOTAL_SAMPLES; i++) {
  const t = i / SAMPLE_RATE;
  const fade = t > DURATION - 1.4 ? Math.max(0, (DURATION - t) / 1.4) : 1.0;
  const l = Math.tanh(left[i] * 1.08) * fade * fade;
  const r = Math.tanh(right[i] * 1.08) * fade * fade;
  left[i] = l;
  right[i] = r;
  peak = Math.max(peak, Math.abs(l), Math.abs(r));
}

const norm = peak > 0 ? 0.86 / peak : 1.0;
const dataBytes = TOTAL_SAMPLES * 4;
const buf = Buffer.alloc(44 + dataBytes);
buf.write("RIFF", 0); buf.writeUInt32LE(36 + dataBytes, 4); buf.write("WAVE", 8);
buf.write("fmt ", 12); buf.writeUInt32LE(16, 16); buf.writeUInt16LE(1, 20); buf.writeUInt16LE(2, 22);
buf.writeUInt32LE(SAMPLE_RATE, 24); buf.writeUInt32LE(SAMPLE_RATE * 4, 28); buf.writeUInt16LE(4, 32); buf.writeUInt16LE(16, 34);
buf.write("data", 36); buf.writeUInt32LE(dataBytes, 40);

for (let i = 0; i < TOTAL_SAMPLES; i++) {
  buf.writeInt16LE(Math.max(-32768, Math.min(32767, Math.round(left[i] * norm * 32767))), 44 + i * 4);
  buf.writeInt16LE(Math.max(-32768, Math.min(32767, Math.round(right[i] * norm * 32767))), 44 + i * 4 + 2);
}

const outPath = path.join(path.dirname(fileURLToPath(import.meta.url)), "soundtrack_v5.wav");
fs.writeFileSync(outPath, buf);
console.log(`Generated ${outPath} (${(buf.length / 1024 / 1024).toFixed(2)} MB, ${DURATION}s, peak=${peak.toFixed(3)})`);
