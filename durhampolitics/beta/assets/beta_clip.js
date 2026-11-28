/* Exact start/end YouTube IFrame & Granicus Clip Viewer for /durhampolitics/beta/clip.html */
(function () {
  let ytPlayer = null;
  let pollTimer = null;
  let stopAtEnd = true;
  let clipStart = 0;
  let clipEnd = 0;
  let videoId = "";

  function fmtHMS(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    return [h, m, r].map(v => String(v).padStart(2, "0")).join(":");
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function safePdfHref(pdfParam) {
    if (!pdfParam) return "";
    if (/^[A-Za-z0-9_\-]+$/.test(pdfParam)) {
      return `/durhampolitics/summaries/${pdfParam}.pdf`;
    }
    if (pdfParam.startsWith("/durhampolitics/summaries/") || pdfParam.startsWith("https://rannbar-on.com/durhampolitics/summaries/")) {
      return pdfParam;
    }
    return "";
  }

  function loadYouTubeApi(cb) {
    if (window.YT && window.YT.Player) {
      cb();
      return;
    }
    window.onYouTubeIframeAPIReady = cb;
    const tag = document.createElement("script");
    tag.src = "https://www.youtube.com/iframe_api";
    document.head.appendChild(tag);
  }

  function updateProgress() {
    if (!ytPlayer || typeof ytPlayer.getCurrentTime !== "function") return;
    const cur = ytPlayer.getCurrentTime();
    const nowEl = document.getElementById("clipTimeNow");
    if (nowEl) nowEl.textContent = `Current: ${fmtHMS(cur)}`;

    if (clipEnd > clipStart) {
      const pct = Math.max(0, Math.min(100, ((cur - clipStart) / (clipEnd - clipStart)) * 100));
      const fill = document.getElementById("clipBarFill");
      if (fill) fill.style.width = `${pct.toFixed(1)}%`;

      if (stopAtEnd && cur >= clipEnd) {
        try { ytPlayer.pauseVideo(); } catch (e) {}
        const ban = document.getElementById("clipEndedBanner");
        const txt = document.getElementById("clipEndedText");
        if (txt) txt.textContent = `Relevant section ended at ${fmtHMS(clipEnd)} (started at ${fmtHMS(clipStart)}).`;
        if (ban) ban.classList.add("show");
      }
    }
  }

  window.clipReplay = function () {
    if (!ytPlayer) return;
    stopAtEnd = clipEnd > clipStart;
    const ban = document.getElementById("clipEndedBanner");
    if (ban) ban.classList.remove("show");
    ytPlayer.seekTo(clipStart, true);
    ytPlayer.playVideo();
  };

  window.clipContinue = function () {
    if (!ytPlayer) return;
    stopAtEnd = false;
    const ban = document.getElementById("clipEndedBanner");
    if (ban) ban.classList.remove("show");
    const lbl = document.getElementById("clipWindowLbl");
    if (lbl) lbl.textContent = `Full meeting mode (clip was ${fmtHMS(clipStart)} – ${fmtHMS(clipEnd)})`;
    ytPlayer.playVideo();
  };

  window.clipNudge = function (deltaSec) {
    if (!ytPlayer || typeof ytPlayer.getCurrentTime !== "function") return;
    const next = Math.max(0, ytPlayer.getCurrentTime() + deltaSec);
    if (clipEnd > clipStart && next >= clipEnd) {
      stopAtEnd = false;
    }
    const ban = document.getElementById("clipEndedBanner");
    if (ban) ban.classList.remove("show");
    ytPlayer.seekTo(next, true);
    ytPlayer.playVideo();
  };

  window.clipToggleAutoStop = function () {
    if (!(clipEnd > clipStart)) return;
    stopAtEnd = !stopAtEnd;
    const btn = document.getElementById("autoStopBtn");
    if (btn) btn.textContent = stopAtEnd ? `Auto-stop: ON (${fmtHMS(clipEnd)})` : "Auto-stop: OFF";
  };

  window.__onBetaAuthUnlocked = function () {
    const p = new URLSearchParams(window.location.search);
    videoId = (p.get("v") || "").replace(/[^A-Za-z0-9_\-]/g, "");
    const granicusRaw = p.get("granicus") || "";
    clipStart = Math.max(0, parseInt(p.get("start") || p.get("t") || "0", 10) || 0);
    clipEnd = Math.max(0, parseInt(p.get("end") || "0", 10) || 0);
    if (clipEnd > 0 && clipEnd <= clipStart) clipEnd = 0;
    stopAtEnd = clipEnd > clipStart;

    const title = p.get("title") || (videoId ? `Meeting Clip (${fmtHMS(clipStart)})` : "Durham Meeting Clip");
    const member = p.get("member") || "";
    const date = p.get("date") || "";
    const quote = p.get("quote") || "";
    const pdfHref = safePdfHref(p.get("pdf") || "");

    document.title = `${title} — Clip Viewer`;
    document.getElementById("clipTitle").textContent = title;

    const metaBits = [];
    if (date) metaBits.push(`<span class="clip-badge">${esc(date)}</span>`);
    if (member) metaBits.push(`<span class="clip-badge green">${esc(member)}</span>`);
    if (clipEnd > clipStart) {
      const dur = clipEnd - clipStart;
      metaBits.push(`<span class="clip-badge warn">Clip: ${fmtHMS(clipStart)} &rarr; ${fmtHMS(clipEnd)} (${dur}s)</span>`);
    } else if (clipStart > 0) {
      metaBits.push(`<span class="clip-badge warn">Starts @ ${fmtHMS(clipStart)}</span>`);
    }
    document.getElementById("clipMeta").innerHTML = metaBits.join("");

    if (quote) {
      const qb = document.getElementById("clipQuoteBox");
      qb.innerHTML = `<strong style="color:#93c5fd;">Key Quote:</strong> &ldquo;${esc(quote)}&rdquo;`;
      qb.style.display = "block";
    }

    const controlsEl = document.getElementById("clipControls");

    // Case A: Granicus video clip (historical BOCC 2006-2024)
    if (!videoId && granicusRaw && /^https:\/\/durhamcounty\.granicus\.com\//i.test(granicusRaw)) {
      const frame = document.getElementById("playerFrame");
      frame.innerHTML = `<iframe src="${esc(granicusRaw)}" allowfullscreen></iframe>`;
      controlsEl.innerHTML = `
        <a class="c-btn primary" href="${esc(granicusRaw)}" target="_blank" rel="noopener">&#9654; Open Granicus Video @ ${fmtHMS(clipStart)}</a>
        ${pdfHref ? `<a class="c-btn pdf" href="${esc(pdfHref)}" target="_blank" rel="noopener">&#128196; Executive Summary PDF</a>` : ""}
      `;
      return;
    }

    if (!videoId) {
      document.getElementById("playerFrame").innerHTML =
        `<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);padding:24px;text-align:center;">No video ID provided in URL. Pass <code>?v=&lt;youtube_id&gt;&amp;start=&lt;sec&gt;&amp;end=&lt;sec&gt;</code>.</div>`;
      return;
    }

    const ytDirect = `https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}${clipStart > 0 ? `&t=${clipStart}s` : ""}`;
    controlsEl.innerHTML = `
      <button class="c-btn primary" onclick="clipReplay()">&#8634; Replay Clip (${fmtHMS(clipStart)})</button>
      <button class="c-btn" onclick="clipNudge(-15)">&minus;15s</button>
      <button class="c-btn" onclick="clipNudge(15)">+15s</button>
      <button class="c-btn" onclick="clipNudge(60)">+60s</button>
      ${clipEnd > clipStart ? `<button class="c-btn green" id="autoStopBtn" onclick="clipToggleAutoStop()">Auto-stop: ON (${fmtHMS(clipEnd)})</button>` : ""}
      ${pdfHref ? `<a class="c-btn pdf" href="${esc(pdfHref)}" target="_blank" rel="noopener">&#128196; Executive Summary PDF</a>` : ""}
      <a class="c-btn yt" href="${esc(ytDirect)}" target="_blank" rel="noopener">&#9654; Open on YouTube @ ${fmtHMS(clipStart)}</a>
    `;

    if (clipEnd > clipStart) {
      document.getElementById("clipProgressWrap").style.display = "block";
      document.getElementById("clipWindowLbl").textContent = `Excerpt window: ${fmtHMS(clipStart)} – ${fmtHMS(clipEnd)} (auto-stops at end)`;
    }

    loadYouTubeApi(() => {
      const playerVars = {
        start: clipStart,
        autoplay: 1,
        rel: 0,
        modestbranding: 1,
        playsinline: 1,
      };
      // Note: we enforce auto-stop in JS via getCurrentTime() so "Continue Watching" works seamlessly without reloading the player!
      ytPlayer = new YT.Player("ytPlayerHost", {
        videoId: videoId,
        playerVars: playerVars,
        events: {
          onReady: (ev) => {
            try {
              ev.target.seekTo(clipStart, true);
              ev.target.playVideo();
            } catch (e) {}
            if (pollTimer) clearInterval(pollTimer);
            pollTimer = setInterval(updateProgress, 250);
          },
          onStateChange: () => updateProgress(),
        },
      });
    });
  };
})();
