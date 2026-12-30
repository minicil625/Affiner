(() => {
  const prefersReduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const navShell = document.getElementById("nav-shell");
  const progressBar = document.getElementById("scroll-progress");
  const supportsScrollTimeline = CSS.supports("animation-timeline", "scroll()");

  // Act 1: Hero harmonic wave
  const waveMain = document.getElementById("wave-main");
  const waveBack = document.getElementById("wave-back");

  // Act 2: Optical wipe lens
  const wipeTrack = document.getElementById("wipe");
  const lensSharp = document.getElementById("lens-sharp");
  const scannerBeam = document.getElementById("scanner-beam");
  const wipeStatus = document.getElementById("wipe-status");
  const beats = Array.from(document.querySelectorAll(".beat"));

  // Act 3: Pinned Optical Focus Stage
  const focusTrack = document.getElementById("modes");
  const focusSlides = Array.from(document.querySelectorAll(".focus-slide"));
  const lensBtns = Array.from(document.querySelectorAll(".lens-btn"));
  const rulerSvg = document.getElementById("ruler-svg");
  const focusKey = document.getElementById("focus-key");
  const focusShortcut = document.getElementById("focus-shortcut");
  const apOuter = document.getElementById("ap-ring-outer");
  const apMid = document.getElementById("ap-ring-mid");
  const apInner = document.getElementById("ap-ring-inner");

  let activeLens = 0;

  function setLens(idx) {
    if (idx === activeLens) return;
    activeLens = idx;

    focusSlides.forEach((slide, i) => {
      slide.classList.toggle("is-active", i === idx);
      slide.classList.toggle("is-past", i < idx);
    });

    lensBtns.forEach((btn, i) => {
      const on = i === idx;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });

    if (focusKey && focusShortcut) {
      focusKey.textContent = String(idx + 1);
      focusShortcut.classList.add("is-tick");
      setTimeout(() => focusShortcut.classList.remove("is-tick"), 160);
    }
  }

  // Allow clicking Clean / Improved / JSON buttons to smoothly scroll to that focal stop
  lensBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => {
      if (prefersReduced || !focusTrack) {
        setLens(idx);
        return;
      }
      const rect = focusTrack.getBoundingClientRect();
      const top = window.scrollY + rect.top;
      const scrollable = Math.max(1, focusTrack.offsetHeight - window.innerHeight);
      const stops = [0.08, 0.5, 0.92];
      window.scrollTo({ top: top + stops[idx] * scrollable, behavior: "smooth" });
    });
  });

  function updateWave(flatness) {
    if (!waveMain || !waveBack) return;
    const amp = 1 - flatness;
    const yUp = (70 - 52 * amp).toFixed(1);
    const yDn = (70 + 52 * amp).toFixed(1);
    const yUpB = (70 - 44 * amp).toFixed(1);
    const yDnB = (70 + 44 * amp).toFixed(1);

    waveMain.setAttribute(
      "d",
      `M0 70 C 100 ${yDn}, 200 ${yUp}, 300 70 S 500 ${yDn}, 600 70 S 800 ${yUp}, 900 70 S 1100 ${yDn}, 1200 70`
    );
    waveBack.setAttribute(
      "d",
      `M0 70 C 120 ${yUpB}, 220 ${yDnB}, 340 70 S 560 ${yUpB}, 680 70 S 900 ${yDnB}, 1020 70 S 1140 ${yUpB}, 1200 70`
    );
  }

  function updateWipe(progress) {
    const pct = Math.min(100, Math.max(0, progress * 100));
    if (lensSharp) {
      lensSharp.style.clipPath = `inset(0 ${(100 - pct).toFixed(2)}% 0 0)`;
    }
    if (scannerBeam) {
      scannerBeam.style.left = `${pct.toFixed(2)}%`;
    }

    const activeBeat = pct < 22 ? 0 : pct < 82 ? 1 : 2;
    beats.forEach((b, i) => b.classList.toggle("is-active", i === activeBeat));

    if (wipeStatus) {
      wipeStatus.textContent =
        activeBeat === 0
          ? "01 · RAW THOUGHT"
          : activeBeat === 1
          ? "02 · REFINING LIVE"
          : "03 · PROMPT READY";
    }
  }

  function updateFocus(progress) {
    // Ruler ticks sit at x=150 (01), x=450 (02), x=750 (03) inside 900px centered SVG.
    // Translate from +300px (01 centered under needle) -> -300px (03 centered under needle).
    if (rulerSvg) {
      const tx = 300 - progress * 600;
      rulerSvg.style.transform = `translateX(${tx.toFixed(1)}px)`;
    }

    // Subtle aperture ring expansion + counter-rotation synced to scroll
    if (apOuter && apMid && apInner) {
      const sOuter = 0.88 + progress * 0.24;
      const sMid = 0.84 + progress * 0.28;
      const sInner = 0.8 + progress * 0.32;
      apOuter.style.transform = `scale(${sOuter.toFixed(3)}) rotate(${(progress * 45).toFixed(1)}deg)`;
      apMid.style.transform = `scale(${sMid.toFixed(3)})`;
      apInner.style.transform = `scale(${sInner.toFixed(3)})`;
    }

    const idx = progress < 0.34 ? 0 : progress < 0.68 ? 1 : 2;
    setLens(idx);
  }

  let rafPending = false;
  function onScroll() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => {
      const y = window.scrollY;
      if (navShell) navShell.classList.toggle("is-compact", y > 24);

      if (!supportsScrollTimeline && progressBar && !prefersReduced) {
        const max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
        progressBar.style.transform = `scaleX(${Math.min(1, Math.max(0, y / max))})`;
      }

      if (!prefersReduced) {
        updateWave(Math.min(1, Math.max(0, y / 420)));

        if (wipeTrack) {
          const rect = wipeTrack.getBoundingClientRect();
          const scrollable = Math.max(1, wipeTrack.offsetHeight - window.innerHeight);
          const raw = Math.min(1, Math.max(0, -rect.top / scrollable));
          updateWipe(Math.min(1, Math.max(0, (raw - 0.08) / 0.84)));
        }

        if (focusTrack) {
          const rect = focusTrack.getBoundingClientRect();
          const scrollable = Math.max(1, focusTrack.offsetHeight - window.innerHeight);
          const raw = Math.min(1, Math.max(0, -rect.top / scrollable));
          const focusProg = Math.min(1, Math.max(0, (raw - 0.06) / 0.88));
          updateFocus(focusProg);
        }
      }

      rafPending = false;
    });
  }

  window.addEventListener("scroll", onScroll, { passive: true });
  if (prefersReduced) {
    updateWave(1);
    updateWipe(1);
  } else {
    onScroll();
  }
})();
