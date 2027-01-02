async function request(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
    signal: AbortSignal.timeout(15000),
    headers: {"Content-Type": "application/json", ...options.headers}
  });
  if (response.status === 401) {
    location.replace("login.html");
    throw new Error("Authentication required (401)");
  }
  if (!response.ok) throw new Error("Request failed (" + response.status + ")");
  return response.json();
}

const statusLine = document.querySelector("#status");
const answer = document.querySelector("#answer");
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const drawer = document.querySelector("#navigation-drawer");
const menuToggle = document.querySelector("#menu-toggle");
const healthIndicator = document.querySelector("#backend-health");
const motionToggle = document.querySelector("#motion-toggle");
const scrollProgress = document.querySelector("#scroll-progress");
let activeJob = null;

function closeDrawer() {
  if (!drawer || !menuToggle) return;
  drawer.classList.remove("is-open");
  menuToggle.setAttribute("aria-expanded", "false");
}

if (menuToggle && drawer) menuToggle.addEventListener("click", () => {
  const open = drawer.classList.toggle("is-open");
  menuToggle.setAttribute("aria-expanded", String(open));
});

document.querySelectorAll(".nav-link").forEach(link => link.addEventListener("click", closeDrawer));

function renderAnswer(result) {
  const data = result.result;
  answer.textContent = data
    ? [
      data.message,
      "Agent: " + (data.agent || "Orchestrator collaboration"),
      data.collaborating_agents?.length ? "Collaborating agents: " + data.collaborating_agents.join(", ") : "",
      "Status: " + result.status,
      data.source_references?.length ? "Sources: " + data.source_references.join(", ") : "Sources: none returned",
      data.uncertainty?.length ? "Uncertainty: " + data.uncertainty.join("; ") : "Uncertainty: none returned"
    ].filter(Boolean).join("\n\n")
    : "No result available. " + (result.error_category || "No error category returned.");
  answer.hidden = false;
}

async function monitorJob(jobId) {
  for (let attempt = 0; attempt < 400; attempt++) {
    await pause(1500);
    const result = await request("/api/v1/agents/jobs/" + encodeURIComponent(jobId));
    statusLine.textContent = "Investigation status: " + result.status;
    if (!["queued", "running"].includes(result.status)) {
      renderAnswer(result);
      return;
    }
  }
  statusLine.textContent = "Monitoring timed out. The investigation may still be running.";
}

document.querySelector("#question-form").addEventListener("submit", async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button[type=submit]");
  const question = document.querySelector("#question").value.trim();
  if (!question) return;
  button.disabled = true;
  answer.hidden = true;
  statusLine.textContent = "Submitting investigation…";
  try {
    const job = await request("/api/v1/agents/jobs", {method: "POST", body: JSON.stringify({question})});
    activeJob = job.job_id;
    document.querySelector("#cancel").hidden = false;
    statusLine.textContent = "Investigation queued…";
    await monitorJob(job.job_id);
  } catch (error) {
    statusLine.textContent = error.name === "TimeoutError" ? "Request timed out." : error.message;
  } finally {
    activeJob = null;
    document.querySelector("#cancel").hidden = true;
    button.disabled = false;
  }
});

document.querySelectorAll(".example-prompt").forEach(button => {
  button.addEventListener("click", () => {
    document.querySelector("#question").value = button.dataset.question;
    document.querySelector("#question").focus();
  });
});

document.querySelector("#cancel").addEventListener("click", async () => {
  if (!activeJob) return;
  try {
    await request("/api/v1/agents/jobs/" + encodeURIComponent(activeJob), {method: "DELETE"});
    statusLine.textContent = "Cancellation requested.";
  } catch (error) {
    statusLine.textContent = error.message;
  }
});

async function refreshMetrics() {
  const metrics = document.querySelector("#metrics");
  metrics.textContent = "Loading metrics…";
  try {
    metrics.textContent = JSON.stringify(await request("/health/observability"), null, 2);
  } catch (error) {
    metrics.textContent = "Metrics unavailable. " + error.message;
  }
}

async function refreshHealth() {
  if (!healthIndicator) return;
  try {
    const data = await request("/health");
    healthIndicator.classList.add(data.status === "healthy" ? "is-healthy" : "is-unavailable");
    healthIndicator.querySelector("span:last-child").textContent = data.status === "healthy" ? "Backend healthy" : "Backend degraded";
  } catch (error) {
    healthIndicator.classList.add("is-unavailable");
    healthIndicator.querySelector("span:last-child").textContent = "Backend unavailable";
  }
}

async function refreshDatabaseIntegration() {
  const status = document.querySelector("#postgres-status");
  try {
    const data = await request("/api/v1/database/health");
    status.textContent = data.status === "connected" ? "Connected" : "Unavailable";
    status.className = "status-chip " + (data.status === "connected" ? "status-success" : "status-error");
  } catch (error) {
    status.textContent = "Unavailable";
    status.className = "status-chip status-error";
  }
}

function setupMotion() {
  const stored = localStorage.getItem("nexus-motion");
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const enabled = stored === null ? !reduced : stored === "on";
  document.body.classList.toggle("motion-off", !enabled);
  document.querySelectorAll(".hero-media").forEach(media => enabled ? media.play?.().catch(() => {}) : media.pause?.());
  if (!motionToggle) return;
  motionToggle.setAttribute("aria-pressed", String(enabled));
  motionToggle.textContent = enabled ? "Motion on" : "Motion off";
  motionToggle.addEventListener("click", () => {
    const next = document.body.classList.toggle("motion-off");
    const active = !next;
    localStorage.setItem("nexus-motion", active ? "on" : "off");
    motionToggle.setAttribute("aria-pressed", String(active));
    motionToggle.textContent = active ? "Motion on" : "Motion off";
    document.querySelectorAll(".hero-media").forEach(media => active ? media.play?.().catch(() => {}) : media.pause?.());
  });
}

function setupReveal() {
  const sections = document.querySelectorAll(".reveal");
  if (!("IntersectionObserver" in window) || document.body.classList.contains("motion-off")) {
    sections.forEach(section => section.classList.add("is-visible"));
    return;
  }
  const observer = new IntersectionObserver(entries => entries.forEach(entry => {
    if (entry.isIntersecting) entry.target.classList.add("is-visible");
  }), {threshold: 0.12});
  sections.forEach(section => observer.observe(section));
}

function setupSectionNavigation() {
  const links = [...document.querySelectorAll(".nav-link")];
  const sections = links
    .map(link => document.getElementById(link.dataset.section))
    .filter(Boolean);
  if (!("IntersectionObserver" in window)) return;
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      links.forEach(link => {
        const active = link.dataset.section === entry.target.id;
        link.classList.toggle("is-active", active);
        if (active) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      });
    });
  }, {rootMargin: "-20% 0px -65% 0px", threshold: 0});
  sections.forEach(section => observer.observe(section));
}

async function refreshCustomerRecords() {
  const output = document.querySelector("#customer-records-output");
  if (!output) return;
  output.textContent = "Loading your records…";
  try {
    const [orders, payments, complaints] = await Promise.all([
      request("/api/v1/customers/me/orders"),
      request("/api/v1/customers/me/payments"),
      request("/api/v1/customers/me/complaints"),
    ]);
    output.textContent = JSON.stringify({
      orders: orders.data || [],
      payments: payments.data || [],
      complaints: complaints.data || [],
    }, null, 2);
  } catch (error) {
    output.textContent = "Unable to load your records. " + error.message;
  }
}

function applyRoleView(user) {
  const role = user?.role === "CUSTOMER" ? "CUSTOMER" : "ADMIN";
  const badge = document.querySelector("#session-user");
  if (badge && user?.email) {
    badge.textContent = `${user.email} (${role})`;
    badge.hidden = false;
  }

  document.querySelectorAll("[data-role-only]").forEach(el => {
    el.hidden = el.dataset.roleOnly !== role;
  });
  document.querySelectorAll("[data-role-prompt]").forEach(el => {
    el.hidden = el.dataset.rolePrompt !== role;
  });

  const questionInput = document.querySelector("#question");
  const subtitle = document.querySelector("#workspace-subtitle");
  const hint = document.querySelector("#composer-hint");
  if (role === "CUSTOMER") {
    if (questionInput) questionInput.placeholder = "Why did my payment fail?";
    if (subtitle) subtitle.textContent = "Ask Customer Operations about your orders, payments or support complaints.";
    if (hint) hint.textContent = "Investigations are scoped strictly to your authenticated customer account.";
    refreshCustomerRecords();
  } else {
    refreshMetrics();
    refreshDatabaseIntegration();
  }
}

async function initializeSession() {
  try {
    const user = await request("/auth/me");
    applyRoleView(user);
  } catch {
    // 401 redirects to login.html inside request(); ignore remaining startup noise.
  }
}

document.querySelector("#refresh")?.addEventListener("click", refreshMetrics);
document.querySelector("#refresh-customer-records")?.addEventListener("click", refreshCustomerRecords);
initializeSession();
refreshHealth();
setupMotion();
setupReveal();
setupSectionNavigation();

function setupHeroParallax() {
  const hero = document.querySelector("#home");
  if (!hero || document.body.classList.contains("motion-off") || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  let frame = null;
  window.addEventListener("scroll", () => {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      const shift = Math.min(window.scrollY * 0.12, 90);
      hero.style.setProperty("--hero-shift", `${shift}px`);
      const scale = 1.06 + Math.min(window.scrollY * 0.00002, 0.025);
      hero.style.setProperty("--hero-scale", scale.toFixed(4));
      const total = document.documentElement.scrollHeight - window.innerHeight;
      if (scrollProgress) scrollProgress.style.setProperty("--scroll-progress", `${total > 0 ? (window.scrollY / total) * 100 : 0}%`);
      frame = null;
    });
  }, {passive: true});
}
setupHeroParallax();

document.querySelector("#sign-out")?.addEventListener("click", async () => {
  try {
    await request("/auth/logout", {method: "POST"});
    location.replace("login.html");
  } catch {
    statusLine.textContent = "Unable to sign out. Please try again.";
  }
});

// The access screen is a preview until the backend supplies authentication.
const gate = document.querySelector("#login-gate");
if (gate) {
  const openLanding = () => {
    document.body.classList.remove("gate-open");
    window.scrollTo({top: 0, behavior: "instant"});
  };
  if (location.hash && location.hash !== "#login-gate" && document.getElementById(location.hash.slice(1))) {
    document.body.classList.remove("gate-open");
    document.getElementById(location.hash.slice(1))?.scrollIntoView();
  }
  document.querySelector("#preview-link").addEventListener("click", event => {
    event.preventDefault();
    openLanding();
    history.replaceState(null, "", "#home");
  });
  document.querySelector("#show-login").addEventListener("click", event => {
    event.preventDefault();
    closeDrawer();
    document.body.classList.add("gate-open");
    history.replaceState(null, "", "#login-gate");
    window.scrollTo({top: 0, behavior: "instant"});
  });
  document.querySelector("#login-gate-form").addEventListener("submit", event => {
    event.preventDefault();
    document.querySelector("#gate-status").textContent = "Sign-in is not configured. Continue to the landing page to explore the workspace.";
    document.querySelector("#gate-password").value = "";
  });
}

const nav = document.querySelector(".primary-nav");
if (nav) {
  const indicator = document.createElement("span");
  indicator.className = "nav-indicator";
  indicator.setAttribute("aria-hidden", "true");
  nav.prepend(indicator);
  const positionIndicator = () => {
    const active = nav.querySelector(".nav-link.is-active");
    if (!active) return;
    indicator.style.width = active.offsetWidth + "px";
    indicator.style.height = active.offsetHeight + "px";
    indicator.style.transform = `translate(${active.offsetLeft}px, ${active.offsetTop}px)`;
  };
  new MutationObserver(positionIndicator).observe(nav, {subtree: true, attributes: true, attributeFilter: ["aria-current"]});
  window.addEventListener("resize", positionIndicator);
  requestAnimationFrame(positionIndicator);
}
