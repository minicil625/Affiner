/* ==========================================================================
   AFFINER — DESIGN 5: SIGNAL PRESS
   1. Procedural 60fps Halftone & Punctuation-Matrix Wave Canvas Engine
      (cursor gravity field, scroll velocity shear, act morphing, polarity flip,
       diagonal Act 2 guillotine split, radial switchboard shockwaves)
   2. Zero-layout-thrash Scroll Choreography (cached geometry via ResizeObserver)
   3. Cipher-Scramble Decode Engine (Act 3 Press Stack + Act 4 Switchboard)
   4. Accessible Motion Pause / Reduced-Motion Support
   ========================================================================== */

(function () {
  "use strict";

  const root = document.documentElement;
  const body = document.body;

  /* ---- DOM References ---- */
  const canvas = document.getElementById("signal-canvas");
  const ctx = canvas ? canvas.getContext("2d", { alpha: true }) : null;
  const swissBar = document.getElementById("swiss-bar");
  const actCounter = document.getElementById("act-counter");
  const motionToggle = document.getElementById("motion-toggle");

  const act1 = document.getElementById("act-1");
  const act2 = document.getElementById("act-2");
  const act3 = document.getElementById("act-3");
  const act4 = document.getElementById("act-4");
  const act5 = document.getElementById("act-5");

  const guillotineAfter = document.getElementById("guillotine-after");
  const guillotineBlade = document.getElementById("guillotine-blade");
  const apertureShutter = document.getElementById("aperture-shutter");

  const pressSlots = Array.from(document.querySelectorAll(".press-slot"));
  const pressSheets = pressSlots.map((slot) => slot.querySelector(".press-sheet"));
  const pressNums = pressSlots.map((slot) => slot.querySelector(".press-ghost-num"));

  const slabVoice = document.getElementById("slab-voice");
  const slabSelect = document.getElementById("slab-select");
  const deckTabs = Array.from(document.querySelectorAll(".deck-tab"));
  const deckStageLabel = document.getElementById("deck-stage-label");
  const deckOutput = document.getElementById("deck-output");

  /* ---- Motion State ---- */
  const reducedMotionMQ = window.matchMedia("(prefers-reduced-motion: reduce)");
  let userPaused = false;
  let pageHidden = document.hidden;

  function isMotionBlocked() {
    return reducedMotionMQ.matches || userPaused;
  }

  function updateMotionUI() {
    body.classList.toggle("motion-paused", userPaused);
    if (motionToggle) {
      motionToggle.textContent = userPaused ? "Play motion" : "Pause motion";
    }
  }

  if (motionToggle) {
    motionToggle.addEventListener("click", () => {
      userPaused = !userPaused;
      updateMotionUI();
      if (!isMotionBlocked() && !pageHidden) {
        startLoop();
      } else {
        drawHalftoneFrame(performance.now() * 0.001, true);
      }
    });
  }

  reducedMotionMQ.addEventListener("change", () => {
    if (isMotionBlocked()) {
      drawHalftoneFrame(performance.now() * 0.001, true);
    } else if (!pageHidden) {
      startLoop();
    }
  });

  document.addEventListener("visibilitychange", () => {
    pageHidden = document.hidden;
    if (!pageHidden && !isMotionBlocked()) {
      startLoop();
    }
  });

  /* ---- Cached Geometry (Zero Layout Thrash) ---- */
  const geom = {
    vw: window.innerWidth,
    vh: window.innerHeight,
    docH: document.documentElement.scrollHeight,
    acts: []
  };

  function measureGeometry() {
    geom.vw = window.innerWidth;
    geom.vh = window.innerHeight;
    geom.docH = Math.max(document.documentElement.scrollHeight, geom.vh + 1);
    const list = [act1, act2, act3, act4, act5];
    geom.acts = list.map((el) => {
      if (!el) return { top: 0, height: geom.vh };
      const rect = el.getBoundingClientRect();
      return {
        top: rect.top + window.scrollY,
        height: el.offsetHeight || rect.height || geom.vh
      };
    });
    const act3Top = geom.acts[2] ? geom.acts[2].top : 0;
    let runningTop = act3Top;
    geom.slots = pressSlots.map((el) => {
      const h = el.offsetHeight || geom.vh;
      const entry = { top: runningTop, height: h };
      runningTop += h;
      return entry;
    });
    resizeCanvas();
  }

  /* ---- Canvas Resize ---- */
  let dpr = 1;
  function resizeCanvas() {
    if (!canvas || !ctx) return;
    dpr = Math.min(window.devicePixelRatio || 1, geom.vw < 768 ? 1.5 : 2);
    canvas.width = Math.max(1, Math.floor(geom.vw * dpr));
    canvas.height = Math.max(1, Math.floor(geom.vh * dpr));
    canvas.style.width = geom.vw + "px";
    canvas.style.height = geom.vh + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measureGeometry) : null;
  if (ro) ro.observe(document.documentElement);
  window.addEventListener("resize", measureGeometry, { passive: true });

  /* ---- Pointer Gravity Field & Shockwaves ---- */
  const pointer = {
    x: -9999,
    y: -9999,
    tx: -9999,
    ty: -9999,
    active: false
  };

  const shockwaves = [];

  function spawnShockwave(x, y, color) {
    shockwaves.push({
      x,
      y,
      radius: 16,
      maxRadius: Math.hypot(geom.vw, geom.vh) * 0.92,
      speed: Math.max(geom.vw, geom.vh) * 1.45,
      color,
      alpha: 1
    });
    if (shockwaves.length > 6) shockwaves.shift();
    if (isMotionBlocked()) {
      drawHalftoneFrame(performance.now() * 0.001, true);
    }
  }

  window.addEventListener(
    "pointermove",
    (e) => {
      if (e.pointerType === "touch") return;
      pointer.tx = e.clientX;
      pointer.ty = e.clientY;
      pointer.active = true;
    },
    { passive: true }
  );

  window.addEventListener(
    "pointerleave",
    () => {
      pointer.active = false;
    },
    { passive: true }
  );

  /* ---- Scroll Tracking State ---- */
  const scrollState = {
    y: window.scrollY,
    prevY: window.scrollY,
    velocity: 0,
    smoothVel: 0,
    progress: 0,
    activeAct: 1,
    polarity: "light",
    guillotineCut: 0,
    apertureProgress: 0
  };

  const decodedSheets = new Set();

  function clamp(v, lo, hi) {
    return v < lo ? lo : v > hi ? hi : v;
  }

  function updateScrollChoreography() {
    const sy = window.scrollY;
    const rawVel = sy - scrollState.prevY;
    scrollState.prevY = sy;
    scrollState.y = sy;
    scrollState.velocity = rawVel;
    scrollState.smoothVel += (clamp(rawVel, -80, 80) - scrollState.smoothVel) * 0.16;

    const maxScroll = Math.max(1, geom.docH - geom.vh);
    const totalP = clamp(sy / maxScroll, 0, 1);
    scrollState.progress = totalP;
    root.style.setProperty("--scroll-progress", totalP.toFixed(4));

    const blocked = isMotionBlocked();

    /* Act 1: Hero opposite parallax fallback */
    const g1 = geom.acts[0];
    if (g1 && act1) {
      const heroP = clamp((sy - g1.top) / Math.max(1, g1.height - geom.vh * 0.5), 0, 1);
      act1.style.setProperty("--hero-p", blocked ? "0" : heroP.toFixed(4));
    }

    /* Act 2: Diagonal Guillotine Polarity Flip */
    const g2 = geom.acts[1];
    let cut = 0;
    if (g2 && guillotineAfter) {
      const range = Math.max(1, g2.height - geom.vh);
      cut = clamp((sy - g2.top) / range, 0, 1);
      scrollState.guillotineCut = cut;
      if (!blocked) {
        guillotineAfter.style.setProperty("--cut", cut.toFixed(4));
        if (guillotineBlade) {
          guillotineBlade.style.setProperty("--cut", cut.toFixed(4));
          const bladeOp = cut > 0.01 && cut < 0.99 ? 1 : 0;
          guillotineBlade.style.setProperty("--blade-op", String(bladeOp));
        }
      }
    }

    /* Act 3: 3-Sheet Press Stack 3D Peel + Counter-Scrolling Numerals + Auto-Cipher */
    if (geom.slots && geom.slots.length === 3) {
      geom.slots.forEach((slot, idx) => {
        const sheet = pressSheets[idx];
        const num = pressNums[idx];
        if (!sheet) return;
        const p = clamp((sy - slot.top) / Math.max(1, slot.height), -0.4, 1.2);

        if (!blocked) {
          const peel = idx < 2 ? clamp((sy - (slot.top + slot.height * 0.35)) / (slot.height * 0.65), 0, 1) : 0;
          sheet.style.setProperty("--peel-scale", (1 - peel * 0.075).toFixed(4));
          sheet.style.setProperty("--peel-rot", (peel * 4.5).toFixed(3) + "deg");
          sheet.style.setProperty("--peel-y", (-peel * 2.5).toFixed(3) + "%");
          if (num) {
            num.style.setProperty("--num-shift", clamp(p, -0.5, 1.2).toFixed(4));
          }
        }

        // Trigger cipher scramble once when each sheet locks into view
        const codeId = "sheet-" + (idx + 1) + "-code";
        if (p >= -0.08 && p <= 0.65 && !decodedSheets.has(codeId)) {
          decodedSheets.add(codeId);
          const codeEl = document.getElementById(codeId);
          if (codeEl && codeEl.dataset.cipher) {
            runCipher(codeEl, codeEl.dataset.cipher, 520);
          }
        }
      });
    }

    /* Act 5: Expanding Geometric 'A' Aperture Finale */
    const g5 = geom.acts[4];
    let apP = 0;
    if (g5 && apertureShutter) {
      const range = Math.max(1, g5.height - geom.vh);
      apP = clamp((sy - g5.top + geom.vh * 0.12) / (range + geom.vh * 0.12), 0, 1);
      scrollState.apertureProgress = apP;
      if (!blocked) {
        // Exponential zoom through the geometric A cutout
        const scale = 0.42 + Math.pow(apP, 1.85) * 18.5;
        const op = apP > 0.66 ? clamp(1 - (apP - 0.66) / 0.18, 0, 1) : 1;
        apertureShutter.style.setProperty("--aperture-scale", scale.toFixed(4));
        apertureShutter.style.setProperty("--aperture-op", op.toFixed(4));
      }
    }

    /* Determine Active Act & Polarity for Floating Swiss Bar + Canvas */
    const probeY = sy + geom.vh * 0.35;
    let activeAct = 1;
    let polarity = "light";

    if (geom.acts[4] && probeY >= geom.acts[4].top) {
      activeAct = 5;
      polarity = apP > 0.35 || blocked ? "yellow" : "dark";
    } else if (geom.acts[3] && probeY >= geom.acts[3].top) {
      activeAct = 4;
      polarity = "dark";
    } else if (geom.acts[2] && probeY >= geom.acts[2].top) {
      activeAct = 3;
      if (geom.slots && geom.slots[2] && probeY >= geom.slots[2].top) {
        polarity = "dark";
      } else if (geom.slots && geom.slots[1] && probeY >= geom.slots[1].top) {
        polarity = "yellow";
      } else {
        polarity = "light";
      }
    } else if (geom.acts[1] && probeY >= geom.acts[1].top) {
      activeAct = 2;
      polarity = cut > 0.52 ? "dark" : "light";
    } else {
      activeAct = 1;
      polarity = "light";
    }

    if (activeAct !== scrollState.activeAct) {
      scrollState.activeAct = activeAct;
      if (actCounter) {
        actCounter.textContent = "0" + activeAct + " / 05";
      }
    }

    if (polarity !== scrollState.polarity) {
      scrollState.polarity = polarity;
      if (swissBar) {
        swissBar.dataset.polarity = polarity;
      }
    }
  }

  let scrollScheduled = false;
  window.addEventListener(
    "scroll",
    () => {
      if (!scrollScheduled) {
        scrollScheduled = true;
        requestAnimationFrame(() => {
          scrollScheduled = false;
          updateScrollChoreography();
          if (isMotionBlocked()) {
            drawHalftoneFrame(performance.now() * 0.001, true);
          }
        });
      }
    },
    { passive: true }
  );

  /* ==========================================================================
     PROCEDURAL 60FPS HALFTONE & PUNCTUATION-MATRIX WAVE ENGINE
     ========================================================================== */
  const GLYPHS_WAVE = ["·", "/", "—", "+", "{", "}"];

  function drawHalftonePass(time, opts) {
    const { ink, accent, mode, shearX, clipFn } = opts;
    const vw = geom.vw;
    const vh = geom.vh;
    const step = vw < 560 ? 34 : vw < 1024 ? 38 : 42;
    const cols = Math.ceil(vw / step) + 2;
    const rows = Math.ceil(vh / step) + 2;
    const px = pointer.x;
    const py = pointer.y;
    const pActive = pointer.active;
    const pRadius = vw < 768 ? 130 : 185;

    ctx.save();
    if (clipFn) clipFn();

    ctx.font = '600 11px "JetBrains Mono", ui-monospace, monospace';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    // Batch ambient dots in one path per pass for 60fps performance
    ctx.fillStyle = ink;
    ctx.globalAlpha = opts.baseAlpha;
    ctx.beginPath();

    const specialGlyphs = [];

    for (let r = 0; r < rows; r++) {
      const baseY = r * step;
      const rowShear = ((r % 2 === 0 ? 1 : -1) * shearX) + Math.sin(r * 0.35 + time * 1.1) * (mode === 1 ? 4 : 1.5);

      for (let c = 0; c < cols; c++) {
        const x = c * step + rowShear;
        const y = baseY;

        // Wave pattern per act
        let wave = 0;
        if (mode === 1) {
          // Act 1: organic speech halftone wave
          wave = Math.sin(c * 0.32 + time * 1.45) * Math.cos(r * 0.28 - time * 0.9);
        } else if (mode === 2) {
          // Act 2 post-guillotine: razor-aligned horizontal ruled signal bars
          wave = Math.sin(c * 0.22 - time * 2.1) * 0.5 + 0.5;
        } else if (mode === 3 || mode === 5) {
          // Act 3 / 5: diagonal Swiss press halftone stripes
          wave = Math.sin((c + r) * 0.42 - time * 1.6);
        } else {
          // Act 4: crisp mechanical grid
          wave = Math.sin(c * 0.25 + time * 0.9) * 0.45;
        }

        // Cursor gravity distortion
        let gForce = 0;
        let angle = 0;
        if (pActive) {
          const dx = x - px;
          const dy = y - py;
          const dist = Math.hypot(dx, dy);
          if (dist < pRadius) {
            gForce = (1 - dist / pRadius);
            gForce = gForce * gForce;
            angle = Math.atan2(dy, dx);
          }
        }

        // Shockwave energy from mechanical switchboard
        let shockForce = 0;
        let shockColor = accent;
        for (let s = 0; s < shockwaves.length; s++) {
          const sw = shockwaves[s];
          const d = Math.hypot(x - sw.x, y - sw.y);
          const band = Math.abs(d - sw.radius);
          if (band < 72) {
            const local = (1 - band / 72) * sw.alpha;
            if (local > shockForce) {
              shockForce = local;
              shockColor = sw.color;
            }
          }
        }

        const energy = Math.max(gForce, shockForce);
        const isEdge = x < vw * 0.14 || x > vw * 0.86 || y < vh * 0.14 || y > vh * 0.86;

        if (energy > 0.14 || (isEdge && (c + r) % 7 === 0) || (mode === 2 && (c + r) % 5 === 0)) {
          const glyphIdx = (c * 3 + r * 5) % GLYPHS_WAVE.length;
          const glyph = mode === 2 && energy < 0.2 ? "—" : GLYPHS_WAVE[glyphIdx];
          specialGlyphs.push({
            x: x + (pActive ? Math.cos(angle) * gForce * 12 : 0),
            y: y + (pActive ? Math.sin(angle) * gForce * 12 : 0),
            glyph,
            rot: angle + shearX * 0.03 + (shockForce * 1.4),
            scale: 1 + energy * 1.1,
            alpha: clamp(opts.baseAlpha + energy * 0.72, 0.14, 0.9),
            color: shockForce > 0.2 ? shockColor : gForce > 0.38 ? accent : ink
          });
        } else {
          // Halftone dot
          const radius = clamp(1.15 + (wave + 1) * 0.85, 0.8, 3.1);
          ctx.moveTo(x + radius, y);
          ctx.arc(x, y, radius, 0, Math.PI * 2);
        }
      }
    }

    ctx.fill();

    // Draw interactive punctuation glyphs & shockwave rings
    for (let i = 0; i < specialGlyphs.length; i++) {
      const g = specialGlyphs[i];
      ctx.save();
      ctx.translate(g.x, g.y);
      ctx.rotate(g.rot);
      ctx.scale(g.scale, g.scale);
      ctx.fillStyle = g.color;
      ctx.globalAlpha = g.alpha;
      ctx.fillText(g.glyph, 0, 0);
      ctx.restore();
    }

    ctx.restore();
  }

  function drawHalftoneFrame(time, isStatic) {
    if (!ctx || !canvas) return;
    const vw = geom.vw;
    const vh = geom.vh;
    ctx.clearRect(0, 0, vw, vh);

    // Smooth pointer interpolation
    if (pointer.active) {
      if (pointer.x < -1000) {
        pointer.x = pointer.tx;
        pointer.y = pointer.ty;
      } else {
        pointer.x += (pointer.tx - pointer.x) * (isStatic ? 1 : 0.2);
        pointer.y += (pointer.ty - pointer.y) * (isStatic ? 1 : 0.2);
      }
    }

    // Advance shockwaves
    for (let i = shockwaves.length - 1; i >= 0; i--) {
      const sw = shockwaves[i];
      sw.radius += isStatic ? 0 : sw.speed * 0.016;
      sw.alpha = clamp(1 - sw.radius / sw.maxRadius, 0, 1);
      if (sw.alpha <= 0.01) shockwaves.splice(i, 1);
    }

    const shearX = isStatic ? 0 : clamp(scrollState.smoothVel * 0.35, -18, 18);
    const act = scrollState.activeAct;
    const polarity = scrollState.polarity;

    // Special Split-Polarity Pass during Act 2 Guillotine Transition
    const cut = scrollState.guillotineCut;
    if (act === 2 && !isStatic && cut > 0.02 && cut < 0.98) {
      const pPct = 1.05 - cut * 2.1;
      const topX = vw * (2 + pPct);
      const botX = vw * (-1 + pPct);

      // Upper-left Chalk side: Pitch Carbon turbulent dots
      drawHalftonePass(time, {
        ink: "#0A0A0C",
        accent: "#FF2442",
        mode: 1,
        shearX,
        baseAlpha: 0.1,
        clipFn: () => {
          ctx.beginPath();
          ctx.moveTo(-2 * vw, -vh);
          ctx.lineTo(topX, -vh);
          ctx.lineTo(botX, 2 * vh);
          ctx.lineTo(-2 * vw, 2 * vh);
          ctx.closePath();
          ctx.clip();
        }
      });

      // Lower-right Carbon side: Signal Yellow ruled alignment bars
      drawHalftonePass(time, {
        ink: "#F5E600",
        accent: "#F5F5F0",
        mode: 2,
        shearX: shearX * 0.4,
        baseAlpha: 0.12,
        clipFn: () => {
          ctx.beginPath();
          ctx.moveTo(topX, -vh);
          ctx.lineTo(3 * vw, -vh);
          ctx.lineTo(3 * vw, 2 * vh);
          ctx.lineTo(botX, 2 * vh);
          ctx.closePath();
          ctx.clip();
        }
      });
    } else if (polarity === "dark") {
      drawHalftonePass(time, {
        ink: "#F5E600",
        accent: "#FF2442",
        mode: act,
        shearX,
        baseAlpha: 0.1
      });
    } else if (polarity === "yellow") {
      drawHalftonePass(time, {
        ink: "#0A0A0C",
        accent: "#FF2442",
        mode: act,
        shearX,
        baseAlpha: 0.1
      });
    } else {
      drawHalftonePass(time, {
        ink: "#0A0A0C",
        accent: "#FF2442",
        mode: act,
        shearX,
        baseAlpha: 0.09
      });
    }

    // Draw expanding shockwave outlines
    if (shockwaves.length > 0) {
      ctx.save();
      for (let i = 0; i < shockwaves.length; i++) {
        const sw = shockwaves[i];
        ctx.beginPath();
        ctx.arc(sw.x, sw.y, sw.radius, 0, Math.PI * 2);
        ctx.strokeStyle = sw.color;
        ctx.globalAlpha = sw.alpha * 0.65;
        ctx.lineWidth = 2.5;
        ctx.stroke();
      }
      ctx.restore();
    }

    // Subtle surgical red spark at fine pointer
    if (pointer.active && !isStatic) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(pointer.x, pointer.y, 4, 0, Math.PI * 2);
      ctx.fillStyle = "#FF2442";
      ctx.globalAlpha = 0.85;
      ctx.fill();
      ctx.restore();
    }
  }

  let rafId = 0;
  function loop(now) {
    rafId = 0;
    if (isMotionBlocked() || pageHidden) return;
    scrollState.smoothVel *= 0.9;
    drawHalftoneFrame(now * 0.001, false);
    rafId = requestAnimationFrame(loop);
  }

  function startLoop() {
    if (!rafId && !isMotionBlocked() && !pageHidden) {
      rafId = requestAnimationFrame(loop);
    }
  }

  /* ==========================================================================
     CIPHER-SCRAMBLE TEXT DECODE ENGINE
     ========================================================================== */
  const CIPHER_CHARS = "0123456789ABCDEF/#[]{}_+-=*";
  const activeCiphers = new WeakMap();

  function runCipher(el, targetText, durationMs) {
    if (!el) return;
    const prev = activeCiphers.get(el);
    if (prev) cancelAnimationFrame(prev);

    if (isMotionBlocked()) {
      el.textContent = targetText;
      return;
    }

    const start = performance.now();
    const len = targetText.length;

    function tick(now) {
      const t = clamp((now - start) / durationMs, 0, 1);
      const locked = Math.floor(t * len);
      let out = "";
      for (let i = 0; i < len; i++) {
        const ch = targetText[i];
        if (i < locked || ch === " " || ch === "\n") {
          out += ch;
        } else {
          out += CIPHER_CHARS[(i * 7 + Math.floor(now * 0.04)) % CIPHER_CHARS.length];
        }
      }
      el.textContent = out;
      if (t < 1) {
        activeCiphers.set(el, requestAnimationFrame(tick));
      } else {
        el.textContent = targetText;
        activeCiphers.delete(el);
      }
    }

    activeCiphers.set(el, requestAnimationFrame(tick));
  }

  // Clickable keycap pills on Press Sheets replay cipher decode
  document.querySelectorAll("[data-rescramble]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = document.getElementById(btn.dataset.rescramble);
      if (target && target.dataset.cipher) {
        runCipher(target, target.dataset.cipher, 460);
      }
      const rect = btn.getBoundingClientRect();
      spawnShockwave(rect.left + rect.width * 0.5, rect.top + rect.height * 0.5, "#FF2442");
    });
  });

  /* ==========================================================================
     ACT 4 — MECHANICAL SWITCHBOARD INTERACTION
     ========================================================================== */
  const SWITCH_STAGES = [
    {
      label: "STAGE 00 // RAW INPUT",
      text: "uhh make the retry loop in ./src/net/retry.ts stop hammering the api on 429s"
    },
    {
      label: "STAGE 01 // CLEAN (CTRL+ALT+1)",
      text: "Add exponential backoff to ./src/net/retry.ts so it stops hammering the API on HTTP 429 responses."
    },
    {
      label: "STAGE 02 // ENHANCED (CTRL+ALT+2)",
      text: "Refactor the retry loop in ./src/net/retry.ts:\n• Capped exponential backoff with full jitter\n• Respect Retry-After on HTTP 429 (max 3 retries)\n• Add unit tests for backoff timing"
    },
    {
      label: "STAGE 03 // JSON PAYLOAD (CTRL+ALT+3)",
      text: '{\n  "goal": "capped_exponential_backoff",\n  "file": "./src/net/retry.ts",\n  "constraints": ["jitter", "respect_retry_after_429", "max_3_retries"],\n  "code_untouched": true\n}'
    }
  ];

  let currentStage = 0;

  function setSwitchStage(nextIdx) {
    currentStage = (nextIdx + SWITCH_STAGES.length) % SWITCH_STAGES.length;
    const data = SWITCH_STAGES[currentStage];

    const applyDOM = () => {
      deckTabs.forEach((tab, idx) => {
        const active = idx === currentStage;
        tab.classList.toggle("is-active", active);
        tab.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (deckStageLabel) deckStageLabel.textContent = data.label;
    };

    if (document.startViewTransition && !isMotionBlocked()) {
      document.startViewTransition(applyDOM);
    } else {
      applyDOM();
    }

    runCipher(deckOutput, data.text, 420);
  }

  function handleSlabPress(btn) {
    if (!btn) return;
    btn.classList.add("is-pressed");
    setTimeout(() => btn.classList.remove("is-pressed"), 140);

    const rect = btn.getBoundingClientRect();
    const color = btn.dataset.shock === "red" ? "#FF2442" : "#F5E600";
    spawnShockwave(rect.left + rect.width * 0.5, rect.top + rect.height * 0.5, color);

    setSwitchStage(currentStage + 1);
  }

  if (slabVoice) {
    slabVoice.addEventListener("click", () => handleSlabPress(slabVoice));
  }

  if (slabSelect) {
    slabSelect.addEventListener("click", () => handleSlabPress(slabSelect));
  }

  deckTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const idx = Number(tab.dataset.stage || 0);
      const rect = tab.getBoundingClientRect();
      spawnShockwave(rect.left + rect.width * 0.5, rect.top + rect.height * 0.5, "#F5E600");
      setSwitchStage(idx);
    });
  });

  /* ---- Boot ---- */
  measureGeometry();
  updateMotionUI();
  updateScrollChoreography();
  drawHalftoneFrame(0, isMotionBlocked());
  if (!isMotionBlocked() && !pageHidden) {
    startLoop();
  }
})();
