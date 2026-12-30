(() => {
  const prefersReduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const dialTrack = document.getElementById("dial");
  const rotor = document.getElementById("dial-rotor");
  const pills = Array.from(document.querySelectorAll(".step-pill"));
  const panels = Array.from(document.querySelectorAll(".dial-panel"));
  const glyphs = [0, 1, 2, 3].map((i) => document.getElementById(`glyph-${i}`));

  const manifesto = document.getElementById("manifesto");
  const phrases = Array.from(document.querySelectorAll(".m-phrase"));

  let activeIdx = 0;

  function setDialStep(idx) {
    if (idx === activeIdx) return;
    activeIdx = idx;

    pills.forEach((p, i) => {
      const active = i === idx;
      p.classList.toggle("is-active", active);
      p.setAttribute("aria-selected", active ? "true" : "false");
    });

    panels.forEach((panel, i) => panel.classList.toggle("is-active", i === idx));
    glyphs.forEach((g, i) => {
      if (g) g.classList.toggle("is-active", i === idx);
    });
  }

  pills.forEach((pill, idx) => {
    pill.addEventListener("click", () => {
      if (prefersReduced || !dialTrack) {
        setDialStep(idx);
        return;
      }
      const rect = dialTrack.getBoundingClientRect();
      const top = window.scrollY + rect.top;
      const scrollable = Math.max(1, dialTrack.offsetHeight - window.innerHeight);
      window.scrollTo({ top: top + (idx / 4 + 0.08) * scrollable, behavior: "smooth" });
    });
  });

  const supportsScrollTimeline = CSS.supports("animation-timeline", "scroll()");
  const progressBar = document.getElementById("scroll-progress");

  let rafQueued = false;
  function onScroll() {
    if (rafQueued) return;
    rafQueued = true;
    requestAnimationFrame(() => {
      const y = window.scrollY;
      if (!supportsScrollTimeline && progressBar && !prefersReduced) {
        const scrollable = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
        progressBar.style.transform = `scaleX(${Math.min(1, Math.max(0, y / scrollable))})`;
      }

      // Scrub rotary SVG dial + active stop
      if (dialTrack && !prefersReduced) {
        const rect = dialTrack.getBoundingClientRect();
        const scrollable = Math.max(1, dialTrack.offsetHeight - window.innerHeight);
        const p = Math.min(1, Math.max(0, -rect.top / scrollable));
        if (rotor) {
          rotor.style.transform = `rotate(${(p * 270).toFixed(2)}deg)`;
        }
        const idx = Math.min(3, Math.floor(p * 4));
        setDialStep(idx);
      }

      // Scrub manifesto phrases from dim to illuminated as user scrolls through
      if (manifesto && phrases.length && !prefersReduced) {
        const rect = manifesto.getBoundingClientRect();
        const vh = window.innerHeight;
        const progress = Math.min(1, Math.max(0, (vh * 0.78 - rect.top) / (rect.height * 0.72)));
        const litCount = Math.ceil(progress * phrases.length);
        phrases.forEach((ph, i) => ph.classList.toggle("is-lit", i < litCount));
      }

      rafQueued = false;
    });
  }

  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  // Fallback for browsers without native CSS view() reveals
  const supportsViewTimeline = CSS.supports("(animation-timeline: view()) and (animation-range: entry)");
  if (!supportsViewTimeline && !prefersReduced) {
    document.documentElement.classList.add("js-sda-fallback");
    const observer = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
            observer.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.14 }
    );
    document.querySelectorAll(".reveal-fade").forEach((el) => observer.observe(el));
  }

  // Copy command button
  const copyBtn = document.getElementById("obsidian-copy");
  const cmdEl = document.getElementById("obsidian-cmd");
  if (copyBtn && cmdEl) {
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(cmdEl.textContent.trim());
        copyBtn.textContent = "Copied";
        setTimeout(() => (copyBtn.textContent = "Copy"), 1800);
      } catch {
        copyBtn.textContent = "Select text";
      }
    });
  }
})();
