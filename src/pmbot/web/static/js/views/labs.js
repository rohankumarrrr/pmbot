(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtTs, badge, buildTable, syncSeg } = PM;

  const renderLabs = () => {
    const snap = state.snapshot;
    const pulse = state.pulse || (snap && snap.pulse);
    if (!snap) return;

    const gg = $("labs-gates-grid");
    gg.textContent = "";
    for (const g of snap.gates || []) {
      const card = el("div", "gate-card");
      const top = el("div", "eng-head");
      const kind =
        g.status === "PASS" ? "pass" : g.status === "READY_TO_BUILD" ? "live" : g.status.includes("HALT") ? "halt" : g.status === "PAUSED" ? "est" : "muted";
      top.append(el("div", "eng-title", g.name), badge(g.status.replace(/_/g, " "), kind));
      const track = el("div", "bar-track");
      const fill = el("div", `bar-fill ${g.status === "PASS" ? "payable" : g.status === "READY_TO_BUILD" ? "blue" : "accruing"}`);
      fill.style.width = `${Math.max(2, g.progress_pct || 0)}%`;
      track.append(fill);
      const ul = el("ul", "gate-crit");
      for (const c of g.criteria || []) {
        const li = el("li");
        li.append(el("span", `chk ${c.met ? "met" : "open"}`, c.met ? "✓" : ""), el("span", null, c.label));
        ul.append(li);
      }
      card.append(top, el("div", "kpi-sub", `${g.stage} · ${g.progress_pct}%`), track, el("div", "eng-detail", g.summary), ul);
      gg.append(card);
    }

    const tl = $("labs-timeline");
    tl.textContent = "";
    const exps = (snap.experiments || []).filter((e) => state.expTag === "all" || e.tag === state.expTag);
    if (!exps.length) {
      tl.append(el("div", "empty-state", "No timeline entries match this filter."));
    } else {
      for (const e of exps) {
        const item = el("div", `tl-item ${e.tag}`);
        const top = el("div", "tl-top");
        top.append(el("span", "tl-when", e.when), badge(e.tag.toUpperCase(), e.tag === "experiment" ? "pass" : e.tag === "repair" ? "est" : "sim"));
        item.append(top, el("div", "tl-title", e.title));
        if (e.highlights && e.highlights.length) {
          const ul = el("ul", "tl-bullets");
          for (const h of e.highlights) ul.append(el("li", null, h.slice(0, 260)));
          item.append(ul);
        }
        tl.append(item);
      }
    }

    const tape = (pulse && pulse.tape) || {};
    const tb = $("labs-tape-box");
    tb.textContent = "";
    const head = el("div", "funnel-head");
    head.append(
      el("span", null, `Compressed SBE Tape Quota (${tape.file_count || 0} .jsonl.gz files)`),
      el("span", "mono", `${tape.total_gb || 0} GB / ${tape.quota_gb || 2} GB (${tape.usage_pct || 0}%)`)
    );
    const track = el("div", "bar-track");
    const fill = el("div", `bar-fill ${(tape.usage_pct || 0) > 90 ? "accruing" : "blue"}`);
    fill.style.width = `${Math.max(2, tape.usage_pct || 0)}%`;
    track.append(fill);
    const sub = el("div", "kpi-sub mono");
    sub.style.marginTop = "6px";
    sub.textContent = `Span: ${fmtTs(tape.oldest_ts)} → ${fmtTs(tape.newest_ts)}`;
    tb.append(head, track, sub);

    const rt = $("labs-research-table");
    rt.textContent = "";
    const rfiles = ((snap.research || {}).files) || [];
    rt.append(
      buildTable(
        [{ label: "Dataset" }, { label: "Size", num: true }, { label: "Modified" }],
        rfiles.map((f) => [{ text: f.name, cls: "mono" }, `${f.size_mb} MB`, { text: fmtTs(f.mtime), cls: "mono" }]),
        "No research/out files found."
      )
    );

    renderLogConsole();
  };

  const renderLogConsole = () => {
    const pulse = state.pulse || (state.snapshot && state.snapshot.pulse);
    const host = $("labs-log-console");
    if (!host || !pulse) return;
    const logs = (pulse.logs || []).filter((l) => state.logSrc === "all" || l.source === state.logSrc);
    host.textContent = "";
    if (!logs.length) {
      host.append(el("div", "empty-state", "No logs for selected source."));
      return;
    }
    for (const l of logs.slice(-80)) {
      const row = el("div", `log-line ${l.level}`);
      row.append(el("span", "log-src", l.source), el("span", "log-txt", l.text));
      host.append(row);
    }
    host.scrollTop = host.scrollHeight;
  };

  const wireLabs = () => {
    for (const btn of document.querySelectorAll("#labs-exp-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.expTag = btn.dataset.tag;
        syncSeg("labs-exp-filter", "tag", state.expTag);
        renderLabs();
      });
    }

    for (const btn of document.querySelectorAll("#labs-log-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.logSrc = btn.dataset.src;
        syncSeg("labs-log-filter", "src", state.logSrc);
        renderLogConsole();
      });
    }
  };

  PM.registerView("labs", { render: renderLabs, onPulse: renderLogConsole, wire: wireLabs });
})();
