(() => {
  const prefersReduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const chapters = Array.from(document.querySelectorAll(".chapter-item"));
  const layers = [
    document.getElementById("svg-step-1"),
    document.getElementById("svg-step-2"),
    document.getElementById("svg-step-3"),
    document.getElementById("svg-step-4")
  ];
  const frameStatus = document.getElementById("frame-status");
  const statusTitles = [
    "STEP 01 — CAPTURE",
    "STEP 02 — SHIELD TOKENS",
    "STEP 03 — REFINE ENGINE",
    "STEP 04 — INJECT & RESTORE"
  ];

  let currentChapter = 0;

  function activateChapter(index) {
    if (index === currentChapter) return;
    currentChapter = index;

    chapters.forEach((el, i) => el.classList.toggle("is-active", i === index));
    layers.forEach((layer, i) => {
      if (layer) layer.classList.toggle("is-shown", i === index);
    });
    if (frameStatus) frameStatus.textContent = statusTitles[index] || "";
  }

  // IntersectionObserver syncs sticky SVG state with scrolled chapter
  if ("IntersectionObserver" in window) {
    const chapterObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            const idx = Number(entry.target.dataset.chapter) - 1;
            if (!Number.isNaN(idx)) activateChapter(idx);
          }
        });
      },
      { rootMargin: "-38% 0px -38% 0px", threshold: 0.01 }
    );

    chapters.forEach((el) => {
      chapterObserver.observe(el);
      el.addEventListener("click", () => {
        const idx = Number(el.dataset.chapter) - 1;
        activateChapter(idx);
      });
    });
  }

  // Subtle scroll-linked parallax on the hero prism SVG outgoing beams
  const prismOut1 = document.getElementById("beam-out-1");
  const prismOut3 = document.getElementById("beam-out-3");
  const supportsScrollTimeline = CSS.supports("animation-timeline", "scroll()");
  const progressBar = document.getElementById("scroll-progress");

  let rafPending = false;
  function handleScroll() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => {
      const y = window.scrollY;
      if (!supportsScrollTimeline && progressBar && !prefersReduced) {
        const maxScroll = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
        progressBar.style.transform = `scaleX(${Math.min(1, Math.max(0, y / maxScroll))})`;
      }

      if (!prefersReduced && prismOut1 && prismOut3) {
        const shift = Math.min(28, y * 0.05);
        prismOut1.setAttribute("y2", String(122 - shift));
        prismOut3.setAttribute("y2", String(302 + shift));
      }
      rafPending = false;
    });
  }

  window.addEventListener("scroll", handleScroll, { passive: true });
  handleScroll();

  // Fallback for browsers without native CSS view() reveals
  const supportsViewTimeline = CSS.supports("(animation-timeline: view()) and (animation-range: entry)");
  if (!supportsViewTimeline && !prefersReduced) {
    document.documentElement.classList.add("js-sda-fallback");
    const revealObs = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
            revealObs.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.14 }
    );
    document.querySelectorAll(".reveal-slide").forEach((el) => revealObs.observe(el));
  }

  // Copy PowerShell setup command
  const copyBtn = document.getElementById("copy-ps-btn");
  const psCmd = document.getElementById("ps-cmd");
  if (copyBtn && psCmd) {
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(psCmd.textContent.trim());
        copyBtn.textContent = "Copied";
        setTimeout(() => (copyBtn.textContent = "Copy"), 1800);
      } catch {
        copyBtn.textContent = "Select text";
      }
    });
  }
})();
