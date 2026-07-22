(() => {
  "use strict";

  const form = document.querySelector("#identity-form");
  const tokenInput = document.querySelector("#access-token");
  const fileInput = document.querySelector("#session-file");
  const revealButton = document.querySelector("#reveal-token");
  const verifyInput = document.querySelector("#verify-task");
  const submitButton = document.querySelector("#submit-job");
  const statusText = document.querySelector("#status-text");
  const logs = document.querySelector("#job-logs");
  const downloadArea = document.querySelector("#download-area");
  const tokenError = document.querySelector("#token-error");
  const fileError = document.querySelector("#file-error");
  const communityModal = document.querySelector("#community-modal");
  const communityModalTitle = document.querySelector("#community-modal-title");
  const communityModalClose = document.querySelector("[data-community-modal-close]");
  const backgroundSections = document.querySelectorAll(".site-header, .workspace");
  let polling = null;
  let lastFocusedElement = null;

  function modalControls() {
    return [...communityModal.querySelectorAll("button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex=\"-1\"])")];
  }

  function openCommunityModal(title = "加入交流社群") {
    if (communityModal.hidden) lastFocusedElement = document.activeElement;
    communityModalTitle.textContent = title;
    communityModal.hidden = false;
    backgroundSections.forEach((backgroundSection) => {
      backgroundSection.inert = true;
    });
    document.body.classList.add("community-modal-open");
    communityModalClose.focus();
  }

  function closeCommunityModal() {
    communityModal.hidden = true;
    backgroundSections.forEach((backgroundSection) => {
      backgroundSection.inert = false;
    });
    document.body.classList.remove("community-modal-open");
    if (lastFocusedElement && lastFocusedElement.isConnected && typeof lastFocusedElement.focus === "function") {
      lastFocusedElement.focus();
    }
    lastFocusedElement = null;
  }

  function setError(element, message) {
    element.textContent = message;
    element.hidden = !message;
  }

  function resetProgress() {
    document.querySelectorAll(".step-row").forEach((row) => {
      row.dataset.state = "pending";
      row.querySelector(".step-state").textContent = "Pending";
    });
    logs.replaceChildren();
    downloadArea.replaceChildren();
  }

  function renderStatus(job) {
    const states = { queued: "Queued", running: "Running", succeeded: "Complete", failed: "Failed", skipped: "Skipped", pending: "Pending" };
    (job.steps || []).forEach((step) => {
      const row = document.querySelector(`.step-row[data-step="${step.number}"]`);
      if (row) {
        row.dataset.state = step.state;
        row.querySelector(".step-state").textContent = states[step.state] || "Pending";
      }
    });
    logs.replaceChildren();
    (job.logs || []).forEach((entry) => {
      const item = document.createElement("li");
      item.textContent = entry.message;
      logs.append(item);
    });
    if (job.status === "failed") {
      statusText.textContent = job.error || "Registration failed. Check the session token and try again.";
    } else if (job.status === "succeeded") {
      statusText.textContent = "Registration complete.";
      showDownload(job.downloadUrl);
      openCommunityModal("任务已完成");
    } else {
      statusText.textContent = `${states[job.status] || "Working"} registration.`;
    }
  }

  function showDownload(downloadUrl) {
    if (!downloadUrl || downloadArea.childElementCount) return;
    const downloadButton = document.createElement("button");
    downloadButton.type = "button";
    downloadButton.className = "primary-action";
    downloadButton.textContent = "Download auth.json";
    downloadButton.addEventListener("click", () => {
      downloadButton.disabled = true;
      downloadButton.remove();
      const note = document.createElement("p");
      note.className = "download-note";
      note.textContent = "Download consumed. Run again to generate another file.";
      downloadArea.append(note);
      window.location.assign(downloadUrl);
    }, { once: true });
    downloadArea.append(downloadButton);
  }

  async function poll(statusUrl) {
    try {
      const response = await fetch(statusUrl, { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error("The local server rejected the request.");
      const job = await response.json();
      renderStatus(job);
      if (job.status === "queued" || job.status === "running") {
        polling = window.setTimeout(() => poll(statusUrl), 700);
      } else {
        submitButton.disabled = false;
      }
    } catch (error) {
      statusText.textContent = "The local server rejected the request.";
      submitButton.disabled = false;
    }
  }

  revealButton.addEventListener("click", () => {
    const isVisible = tokenInput.type === "text";
    tokenInput.type = isVisible ? "password" : "text";
    revealButton.setAttribute("aria-pressed", String(!isVisible));
    revealButton.setAttribute("aria-label", isVisible ? "Show token" : "Hide token");
    revealButton.title = isVisible ? "Show token" : "Hide token";
    revealButton.textContent = isVisible ? "Show" : "Hide";
  });

  communityModalClose.addEventListener("click", closeCommunityModal);
  communityModal.addEventListener("click", (event) => {
    if (event.target === communityModal) closeCommunityModal();
  });
  document.addEventListener("keydown", (event) => {
    if (communityModal.hidden) return;
    if (event.key === "Escape") {
      closeCommunityModal();
      return;
    }
    if (event.key === "Tab") {
      const controls = modalControls();
      const first = controls[0];
      const last = controls.at(-1);
      if (!first) {
        event.preventDefault();
      } else if (!communityModal.contains(document.activeElement) || (event.shiftKey && document.activeElement === first)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  fileInput.addEventListener("change", () => {
    setError(fileError, "");
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const session = JSON.parse(String(reader.result));
        const token = session.accessToken || session.access_token;
        if (typeof token !== "string" || !token) throw new Error("missing token");
        tokenInput.value = token;
      } catch (_) {
        setError(fileError, "Choose a session JSON file containing accessToken.");
      } finally {
        fileInput.value = "";
      }
    };
    reader.onerror = () => {
      fileInput.value = "";
      setError(fileError, "Choose a session JSON file containing accessToken.");
    };
    reader.readAsText(file);
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    window.clearTimeout(polling);
    setError(tokenError, "");
    const accessToken = tokenInput.value.trim();
    if (!accessToken) {
      setError(tokenError, "Enter a valid ChatGPT session JWT.");
      tokenInput.focus();
      return;
    }
    resetProgress();
    submitButton.disabled = true;
    statusText.textContent = "Starting registration.";
    const requestBody = JSON.stringify({ accessToken, verifyTask: verifyInput.checked });
    tokenInput.value = "";
    try {
      const response = await fetch("/api/jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: requestBody,
      });
      if (!response.ok) throw new Error("rejected");
      const created = await response.json();
      await poll(created.statusUrl);
    } catch (_) {
      setError(tokenError, "The local server rejected the request.");
      statusText.textContent = "Ready to retry.";
      submitButton.disabled = false;
    }
  });

  openCommunityModal();
})();
