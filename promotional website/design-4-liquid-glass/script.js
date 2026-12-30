(() => {
  const prefersReducedMQ = window.matchMedia("(prefers-reduced-motion: reduce)");
  let prefersReduced = prefersReducedMQ.matches;
  let userPaused = false;
  let pageHidden = document.hidden;

  const canvas = document.getElementById("liquid-canvas");
  const ctx = canvas ? canvas.getContext("2d") : null;
  const motionBtn = document.getElementById("motion-toggle");
  const progressBar = document.getElementById("scroll-progress");
  const supportsScrollSDA =
    typeof CSS !== "undefined" &&
    CSS.supports("animation-timeline", "scroll()") &&
    CSS.supports("animation-range", "0% 100%");

  const heroAct = document.getElementById("hero");
  const heroStage = document.getElementById("hero-stage");

  const lensAct = document.getElementById("lens");
  const refractSharp = document.getElementById("refract-sharp");
  const liquidBar = document.getElementById("liquid-bar");
  const lensStepEl = document.getElementById("lens-step");
  const stepDots = Array.from(document.querySelectorAll(".step-dot"));

  const modesAct = document.getElementById("modes");
  const modeVessel = document.getElementById("mode-vessel");
  const vesselSpecular = document.getElementById("vessel-specular");
  const vesselIndex = document.getElementById("vessel-index");
  const vesselKey = document.getElementById("vessel-key");
  const segThumb = document.getElementById("seg-thumb");
  const segBtns = Array.from(document.querySelectorAll(".seg-btn"));
  const vesselSlides = Array.from(document.querySelectorAll(".vessel-slide"));

  const btnVoice = document.getElementById("btn-voice");
  const btnSelect = document.getElementById("btn-select");
  const liveBadge = document.getElementById("live-badge");
  const liveText = document.getElementById("live-text");

  const finaleAct = document.getElementById("finale");
  const portalRing = document.getElementById("portal-ring");

  const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
  const smoothstep = (e0, e1, x) => {
    const t = clamp((x - e0) / (e1 - e0 || 1), 0, 1);
    return t * t * (3 - 2 * t);
  };

  /* ---- Procedural Fluid Caustic Orbs + Ripples (Canvas 2D, 100% WebView safe) ---- */
  let vw = window.innerWidth;
  let vh = window.innerHeight;
  let dpr = 1;
  const pointer = { x: vw * 0.5, y: vh * 0.35, tx: vw * 0.5, ty: vh * 0.35 };
  const ripples = [];
  let scrollNorm = 0;

  const orbs = [
    { bx: 0.22, by: 0.25, r: 0.42, spx: 0.35, spy: 0.27, color: "rgba(56, 189, 248, 0.34)" },
    { bx: 0.78, by: 0.32, r: 0.38, spx: -0.28, spy: 0.32, color: "rgba(45, 212, 191, 0.30)" },
    { bx: 0.52, by: 0.78, r: 0.40, spx: 0.22, spy: -0.24, color: "rgba(251, 191, 36, 0.20)" },
    { bx: 0.32, by: 0.62, r: 0.32, spx: -0.31, spy: -0.19, color: "rgba(125, 211, 252, 0.28)" }
  ];

  function resizeCanvas() {
    vw = window.innerWidth;
    vh = window.innerHeight;
    if (!canvas || !ctx) return;
    dpr = Math.min(window.devicePixelRatio || 1, vw < 768 ? 1.25 : 1.75);
    canvas.width = Math.max(1, Math.floor(vw * dpr));
    canvas.height = Math.max(1, Math.floor(vh * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function spawnRipple(x, y) {
    ripples.push({ x, y, r: 16, maxR: Math.max(vw, vh) * 0.72, alpha: 0.75 });
  }

  function drawFluid(t, staticFrame) {
    if (!ctx) return;
    ctx.clearRect(0, 0, vw, vh);

    pointer.x += (pointer.tx - pointer.x) * (staticFrame ? 1 : 0.08);
    pointer.y += (pointer.ty - pointer.y) * (staticFrame ? 1 : 0.08);

    const minDim = Math.min(vw, vh);
    const scrollShift = scrollNorm * 0.55;

    for (let i = 0; i < orbs.length; i++) {
      const o = orbs[i];
      const cx = (o.bx + Math.sin(t * o.spx + i * 1.7 + scrollShift * 3) * 0.14) * vw + (pointer.x - vw * 0.5) * 0.08;
      const cy = (o.by + Math.cos(t * o.spy + i * 2.1 - scrollShift * 2.4) * 0.14) * vh + (pointer.y - vh * 0.5) * 0.08;
      const rad = Math.max(160, o.r * minDim * (1 + 0.08 * Math.sin(t * 0.6 + i)));

      const grad = ctx.createRadialGradient(cx, cy, rad * 0.05, cx, cy, rad);
      grad.addColorStop(0, o.color);
      grad.addColorStop(1, "rgba(237, 243, 250, 0)");
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(cx, cy, rad, 0, Math.PI * 2);
      ctx.fill();
    }

    // Flowing caustic specular light ribbons
    ctx.save();
    ctx.lineWidth = 1.5;
    for (let k = 0; k < 3; k++) {
      ctx.beginPath();
      const baseY = vh * (0.28 + k * 0.24) + Math.sin(t * 0.4 + k) * 18;
      for (let x = 0; x <= vw; x += Math.max(24, vw / 28)) {
        const y = baseY + Math.sin(x * 0.005 + t * (0.7 + k * 0.2) + scrollNorm * 6) * 26;
        if (x === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = k === 1 ? "rgba(255, 255, 255, 0.55)" : "rgba(14, 165, 233, 0.14)";
      ctx.stroke();
    }
    ctx.restore();

    // Expanding liquid ripples from interactive keycaps
    for (let i = ripples.length - 1; i >= 0; i--) {
      const rp = ripples[i];
      if (!staticFrame) {
        rp.r += 11;
        rp.alpha = clamp(1 - rp.r / rp.maxR, 0, 1) * 0.65;
      }
      ctx.save();
      ctx.beginPath();
      ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(14, 165, 233, ${rp.alpha.toFixed(3)})`;
      ctx.lineWidth = 3;
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(rp.x, rp.y, rp.r * 0.96, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(255, 255, 255, ${(rp.alpha * 1.1).toFixed(3)})`;
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.restore();
      if (rp.alpha <= 0.01) ripples.splice(i, 1);
    }
  }

  /* ---- Act 3 Mode Switcher ---- */
  let activeMode = 0;
  const modeTitles = ["01 · CLEAN", "02 · ENHANCED", "03 · JSON"];

  function setMode(idx) {
    if (idx === activeMode) return;
    activeMode = idx;
    if (modeVessel) modeVessel.setAttribute("data-tint", String(idx));
    if (vesselIndex) vesselIndex.textContent = modeTitles[idx];
    if (vesselKey) vesselKey.textContent = String(idx + 1);
    if (segThumb) segThumb.style.transform = `translateX(${idx * 100}%)`;
    segBtns.forEach((b, i) => {
      b.classList.toggle("is-active", i === idx);
      b.setAttribute("aria-selected", i === idx ? "true" : "false");
    });
    vesselSlides.forEach((s, i) => s.classList.toggle("is-active", i === idx));
  }

  segBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => {
      setMode(idx);
      const r = btn.getBoundingClientRect();
      spawnRipple(r.left + r.width * 0.5, r.top + r.height * 0.5);
      if (!prefersReduced && !userPaused && modesAct) {
        const top = window.scrollY + modesAct.getBoundingClientRect().top;
        const travel = Math.max(1, modesAct.offsetHeight - vh);
        const stops = [0.06, 0.5, 0.92];
        window.scrollTo({ top: top + stops[idx] * travel, behavior: "smooth" });
      }
    });
  });

  /* ---- Act 4 Interactive Liquid Keycaps ---- */
  const liveStages = [
    { badge: "RAW", text: "“uhh make a login page in app dot py”" },
    { badge: "CLEAN", text: "“Create a login page in app.py.”" },
    { badge: "ENHANCED", text: "“Build a responsive login page in app.py with Google OAuth and validation.”" },
    { badge: "JSON", text: '{ "goal": "Login page", "file": "app.py", "auth": "Google OAuth" }' }
  ];
  let liveIdx = 0;

  function fireKeycap(btn) {
    liveIdx = (liveIdx + 1) % liveStages.length;
    if (liveBadge) liveBadge.textContent = liveStages[liveIdx].badge;
    if (liveText) liveText.textContent = liveStages[liveIdx].text;
    const r = btn.getBoundingClientRect();
    spawnRipple(r.left + r.width * 0.5, r.top + r.height * 0.5);
    if (prefersReduced || userPaused) drawFluid(0.8, true);
  }

  if (btnVoice) btnVoice.addEventListener("click", () => fireKeycap(btnVoice));
  if (btnSelect) btnSelect.addEventListener("click", () => fireKeycap(btnSelect));

  /* ---- Scroll Choreography (Batched, Zero Layout Thrash) ---- */
  let scrollQueued = false;
  function updateScroll() {
    const sy = window.scrollY;
    const maxScroll = Math.max(1, document.documentElement.scrollHeight - vh);
    scrollNorm = clamp(sy / maxScroll, 0, 1);

    if (!supportsScrollSDA && progressBar) {
      progressBar.style.transform = `scaleX(${scrollNorm.toFixed(4)})`;
    }

    if (prefersReduced || userPaused) return;

    // Act 1: Hero gentle glass lift & melt
    if (heroAct && heroStage) {
      const rect = heroAct.getBoundingClientRect();
      const travel = Math.max(1, heroAct.offsetHeight - vh);
      const hp = clamp(-rect.top / travel, 0, 1);
      const melt = smoothstep(0.15, 0.95, hp);
      heroStage.style.transform = `scale(${(1 + melt * 0.14).toFixed(3)}) translate3d(0, ${(-melt * 32).toFixed(1)}px, 0)`;
      heroStage.style.opacity = (1 - melt * 0.85).toFixed(3);
    }

    // Act 2: Sliding Liquid Glass Magnifying Lens
    if (lensAct && refractSharp && liquidBar) {
      const rect = lensAct.getBoundingClientRect();
      const travel = Math.max(1, lensAct.offsetHeight - vh);
      const raw = clamp(-rect.top / travel, 0, 1);
      const wipe = clamp((raw - 0.08) / 0.84, 0, 1);
      const pct = wipe * 100;
      refractSharp.style.clipPath = `inset(0 ${(100 - pct).toFixed(2)}% 0 0)`;
      liquidBar.style.left = `${pct.toFixed(2)}%`;

      const stepIdx = pct < 22 ? 0 : pct < 80 ? 1 : 2;
      if (lensStepEl) {
        lensStepEl.textContent =
          stepIdx === 0 ? "01 · RAW INPUT" : stepIdx === 1 ? "02 · LIQUID REFRACTION" : "03 · PROMPT READY";
      }
      stepDots.forEach((d, i) => d.classList.toggle("is-active", i === stepIdx));
    }

    // Act 3: Morphing Liquid Glass Modes
    if (modesAct) {
      const rect = modesAct.getBoundingClientRect();
      const travel = Math.max(1, modesAct.offsetHeight - vh);
      const mp = clamp(-rect.top / travel, 0, 1);
      if (vesselSpecular) {
        vesselSpecular.style.transform = `translate3d(${((mp - 0.5) * 44).toFixed(1)}%, 0, 0)`;
      }
      setMode(mp < 0.34 ? 0 : mp < 0.68 ? 1 : 2);
    }

    // Act 5: Expanding Crystal Portal Ring
    if (finaleAct && portalRing) {
      const rect = finaleAct.getBoundingClientRect();
      const fp = clamp((vh - rect.top) / (finaleAct.offsetHeight + vh * 0.2), 0, 1);
      const scale = 0.72 + smoothstep(0.1, 0.85, fp) * 0.55;
      portalRing.style.transform = `scale(${scale.toFixed(3)})`;
      portalRing.style.opacity = (0.35 + smoothstep(0.1, 0.6, fp) * 0.65).toFixed(3);
    }
  }

  window.addEventListener(
    "scroll",
    () => {
      if (!scrollQueued) {
        scrollQueued = true;
        requestAnimationFrame(() => {
          scrollQueued = false;
          updateScroll();
        });
      }
    },
    { passive: true }
  );

  window.addEventListener(
    "pointermove",
    (e) => {
      pointer.tx = e.clientX;
      pointer.ty = e.clientY;
    },
    { passive: true }
  );

  window.addEventListener("resize", () => {
    resizeCanvas();
    updateScroll();
  }, { passive: true });

  /* ---- Pause / Play Motion Toggle (WCAG 2.2.2) ---- */
  let rafId = 0;
  function tick(now) {
    rafId = 0;
    if (prefersReduced || userPaused || pageHidden) return;
    drawFluid(now * 0.001, false);
    rafId = requestAnimationFrame(tick);
  }

  function startLoop() {
    if (!rafId && !prefersReduced && !userPaused && !pageHidden) {
      rafId = requestAnimationFrame(tick);
    }
  }

  if (motionBtn) {
    motionBtn.addEventListener("click", () => {
      userPaused = !userPaused;
      document.body.classList.toggle("motion-paused", userPaused);
      motionBtn.textContent = userPaused ? "Play motion" : "Pause motion";
      if (userPaused) {
        if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
        drawFluid(1.2, true);
      } else {
        startLoop();
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    pageHidden = document.hidden;
    if (!pageHidden) startLoop();
  });

  prefersReducedMQ.addEventListener("change", (e) => {
    prefersReduced = e.matches;
    if (prefersReduced) {
      if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
      drawFluid(1.2, true);
    } else {
      startLoop();
    }
  });

  resizeCanvas();
  updateScroll();
  if (prefersReduced) {
    drawFluid(1.2, true);
  } else {
    startLoop();
  }
})();
