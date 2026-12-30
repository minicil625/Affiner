(() => {
  const prefersReduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const header = document.getElementById("site-header");
  const track = document.getElementById("transform");
  const slides = Array.from(document.querySelectorAll(".stage-slide"));
  const tabs = Array.from(document.querySelectorAll(".mode-tab"));
  const dots = Array.from(document.querySelectorAll(".stage-dot"));
  const capsule = document.getElementById("mode-capsule");
  const ribbonRaw = document.getElementById("ribbon-raw");
  const ribbonClean = document.getElementById("ribbon-clean");

  const keycapRow = document.getElementById("keycap-row");
  const k1 = document.getElementById("k-1");
  const k2 = document.getElementById("k-2");
  const kPlus3 = document.getElementById("k-plus-3");
  const k3 = document.getElementById("k-3");

  const hudStates = [
    { k1: "Ctrl", k2: "Win", k3: null },
    { k1: "Ctrl", k2: "Alt", k3: "1" },
    { k1: "Ctrl", k2: "Alt", k3: "2" },
    { k1: "Ctrl", k2: "Alt", k3: "3" }
  ];

  let activeStep = 0;

  function setStep(step) {
    if (step === activeStep) return;
    activeStep = step;

    slides.forEach((slide, idx) => {
      slide.classList.toggle("is-active", idx === step);
      slide.classList.toggle("is-past", idx < step);
    });

    tabs.forEach((tab, idx) => {
      const active = idx === step;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    });

    dots.forEach((dot, idx) => dot.classList.toggle("is-active", idx === step));

    if (capsule) capsule.style.transform = `translateX(${step * 100}%)`;

    if (ribbonRaw && ribbonClean) {
      ribbonRaw.style.opacity = step === 0 ? "0.95" : "0.14";
      ribbonClean.style.strokeDashoffset = step === 0 ? "720" : "0";
    }

    const hud = hudStates[step];
    if (hud && keycapRow) {
      keycapRow.classList.add("is-pressed");
      setTimeout(() => keycapRow.classList.remove("is-pressed"), 180);
      k1.textContent = hud.k1;
      k2.textContent = hud.k2;
      if (hud.k3) {
        kPlus3.classList.remove("is-hidden");
        k3.classList.remove("is-hidden");
        k3.textContent = hud.k3;
      } else {
        kPlus3.classList.add("is-hidden");
        k3.classList.add("is-hidden");
      }
    }
  }

  tabs.forEach((tab, idx) => {
    tab.addEventListener("click", () => {
      if (prefersReduced) {
        setStep(idx);
        return;
      }
      const rect = track.getBoundingClientRect();
      const trackTop = window.scrollY + rect.top;
      const scrollable = Math.max(1, track.offsetHeight - window.innerHeight);
      window.scrollTo({ top: trackTop + (idx / 4 + 0.08) * scrollable, behavior: "smooth" });
    });
  });

  const supportsScrollTimeline = CSS.supports("animation-timeline", "scroll()");
  const progressBar = document.getElementById("scroll-progress");
  let ticking = false;

  function onScroll() {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      const y = window.scrollY;
      if (header) header.classList.toggle("is-scrolled", y > 24);

      if (!supportsScrollTimeline && progressBar && !prefersReduced) {
        const scrollable = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
        progressBar.style.transform = `scaleX(${Math.min(1, Math.max(0, y / scrollable))})`;
      }

      if (track && !prefersReduced) {
        const rect = track.getBoundingClientRect();
        const scrollable = Math.max(1, track.offsetHeight - window.innerHeight);
        const progress = Math.min(1, Math.max(0, -rect.top / scrollable));
        setStep(Math.min(3, Math.floor(progress * 4)));
      }
      ticking = false;
    });
  }

  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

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
    document.querySelectorAll(".reveal-up").forEach((el) => observer.observe(el));
  }
})();
