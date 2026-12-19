/* Presentation only. Use generated incident decisions and evidence, not browser inference. */
(() => {
  "use strict";
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  };
  const arr = value => Array.isArray(value) ? value : [];
  const time = value => typeof value === "string" && value ? new Date(value) : null;
  const valid = t => t instanceof Date && Number.isFinite(t.getTime());
  const fmt = value => valid(time(value)) ? time(value).toLocaleString(undefined, {
    month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit",timeZoneName:"short",
  }) : "Not recorded";
  const briefTime = value => valid(time(value)) ? time(value).toLocaleTimeString(undefined,{hour:"numeric",minute:"2-digit"}) : "—";
  const names = {resolver_probe:"Resolver probes",internet_probe:"Internet probes",gateway_probe:"LAN gateway"};
  const headings = {resolver_probe:"wanResolverHeading",internet_probe:"wanInternetHeading",gateway_probe:"lanHeading"};
  const labels = {active:"Open",recovering:"Recovery unverified",complete:"Recovered"};
  const range = (start,end) => {
    const a = time(start), b = time(end);
    return valid(a) && valid(b) && b >= a ? {start:a,end:b} : null;
  };
  const read = async path => {
    try {
      const res = await fetch(path,{cache:"no-store",signal:AbortSignal.timeout(4000)});
      return res.ok ? await res.json() : null;
    } catch { return null; }
  };
  const currentChoice = {mode:"current"};
  function route() {
    const p = new URLSearchParams(location.search), view = p.get("view"), event = p.get("event");
    if (view === "interval") return {mode:view,start:p.get("start"),end:p.get("end")};
    if (event) return {mode:"incident",event};
    return view === "history" ? {mode:view} : view === "current" || view === "incident" ? currentChoice : null;
  }
  function setRoute(choice) {
    const url = new URL(location.href);
    for (const k of ["view","event","start","end"]) url.searchParams.delete(k);
    if (choice) {
      url.searchParams.set("view",choice.mode);
      for (const k of ["event","start","end"]) if (choice[k]) url.searchParams.set(k,choice[k]);
    }
    if (url.href !== location.href) history.pushState(null,"",url);
  }
  const button = (label,action,cls = "button-link") => {
    const b = el("button",label,cls); b.type = "button"; b.addEventListener("click",action); return b;
  };
  function sampleTable(rows) {
    const wrap = el("div",null,"incident-table-wrap");
    wrap.tabIndex = 0; wrap.setAttribute("role","region"); wrap.setAttribute("aria-label","Recorded probe samples");
    const table = el("table"), top = el("thead"), cols = el("tr"), tbody = el("tbody");
    for (const field of ["Observed","Probe","p95","Jitter","Loss","Evidence"]) {
      const th = el("th",field); th.scope = "col"; cols.append(th);
    }
    top.append(cols); table.append(top);
    const metric = (x,unit) => Number.isFinite(x) ? x + unit : "—";
    for (const row of rows) {
      const tr = el("tr");
      const kind = row.sustained_bad === true ? "Sustained" : row.operator_bad === true ? "Anomalous" : "Measured";
      for (const v of [fmt(row.ts),row.target_label || names[row.target_class] || "Probe",
        metric(row.p95_ms," ms"),metric(row.jitter_ms," ms"),metric(row.loss_pct,"%"),kind]) tr.append(el("td",v));
      tbody.append(tr);
    }
    table.append(tbody); wrap.append(table); return wrap;
  }
  function create({root,refresh,chartAvailable,chartSamples}) {
    const panel = document.getElementById("incidentInspector"), body = document.getElementById("incidentInspectorBody");
    const heading = document.getElementById("incidentInspectorTitle");
    let catalog = null, current = null, choice = null, selection = null, focus = null;
    let request = 0, loading = null, fetchedAt = 0, offset = 0, returnFocus = null;
    const recent = () => arr(catalog?.canonical_events || catalog?.events);
    const idOf = item => item?.canonical_event_id || item?.event_id;
    function find(id) {
      return recent().find(e => idOf(e) === id || e.event_id === id) ||
        recent().find(e => e.legacy_event_id === id) ||
        arr(catalog?.legacy_aliases).find(e => e.legacy_event_id === id) ||
        recent().find(e => arr(e.legacy_event_ids).includes(id));
    }
    function refreshSources() {
      if (!loading && Date.now() - fetchedAt > 30000) {
        loading = Promise.all([read("./investigation_catalog.json"),read("./investigation.json")]).then(([list,now]) => {
          const prior = current;
          catalog = list; current = now; fetchedAt = Date.now();
          if (choice?.mode === "current" && prior?.generated_at !== now?.generated_at &&
              !body.contains(document.activeElement) && !body.querySelector("details[open]") && !focus) renderIncident(now);
          refresh();
        }).finally(() => { loading = null; });
      }
      return loading || Promise.resolve();
    }
    function panelOpen(open) { panel.hidden = !open; root.classList.toggle("inspector-open",open); refresh(); }
    function header(title,note = "") {
      heading.textContent = title;
      document.getElementById("incidentInspectorNote").textContent = note;
      body.replaceChildren();
    }
    function close(writeUrl = true) {
      ++request; choice = selection = focus = null;
      if (writeUrl) setRoute(null);
      panelOpen(false);
      const previous = returnFocus, key = previous?.dataset?.incidentKey;
      returnFocus = null;
      requestAnimationFrame(() => {
        const marked = key && [...document.querySelectorAll("[data-incident-key]")].find(node => node.dataset.incidentKey === key);
        const target = marked || (previous?.isConnected && !panel.contains(previous) ? previous : document.getElementById("incidentHistoryButton"));
        target?.focus({preventScroll:true});
      });
    }
    function claim(data,title,lines,span,groups) {
      const card = el("section",null,"incident-claim");
      card.append(el("h4",title));
      for (const line of lines.filter(Boolean)) card.append(el("p",line));
      if (span) {
        const rows = arr(data.timeline_samples).filter(row => {
          const at = time(row.ts);
          return valid(at) && at >= span.start && at <= span.end && groups.includes(row.target_class);
        });
        const details = el("details"), summary = el("summary","Measurements and timestamps");
        details.append(summary,el("p",fmt(span.start.toISOString()) + " to " + fmt(span.end.toISOString()),"small"));
        if (rows.length) {
          details.append(el("p","Recorded sample excerpt (" + rows.length + "). Not every sample is retained.","small"),sampleTable(rows));
        } else {
          const retained = chartSamples(span,groups);
          if (retained.length) details.append(el("p","No archived excerpt. These are measurements from the dashboard’s retained chart window, not a replay of the original classification.","small"),sampleTable(retained));
          else details.append(el("p","No matching sample excerpt was retained.","small"));
        }
        card.append(button("Focus evidence",() => {
          if (chartAvailable(span)) {
            focus = span; refresh();
            document.getElementById(headings[groups[0]])?.scrollIntoView({block:"center"});
          }
          details.open = true;
          summary.focus({preventScroll:true});
        }),details);
      }
      body.append(card);
    }
    function sourceRecord(data) {
      const details = el("details"), summary = el("summary","Source record (JSON)");
      details.append(summary);
      details.addEventListener("toggle",() => {
        if (details.open && details.childElementCount === 1) {
          const pre = el("pre",JSON.stringify(data,null,2),"incident-source-record");
          pre.tabIndex = 0;
          details.append(pre);
        }
      });
      body.append(details);
    }
    function renderManual(data) {
      const window = data.requested_window;
      const span = range(window?.start,window?.end);
      selection = span ? {focus:span} : null;
      header("Requested investigation",span ? fmt(window.start) + " to " + fmt(window.end) : "");
      claim(data,"Recorded measurements",[
        "This is evidence for a manually requested window, not an automatic incident decision.",
        data.status === "no_samples" ? "No measurements were found in the requested window." : null,
      ],span,Object.keys(names));
      sourceRecord(data);
      refresh();
    }
    function renderIncident(data,historical = false,id = null) {
      if (data?.mode === "manual_requested_window") { renderManual(data); return; }
      const record = data?.incident_record, e = data?.selected_event;
      if (!record || !e) {
        header(historical || !data ? "Incident evidence unavailable" : "No sustained incident selected",
          historical || !data ? "The requested record could not be loaded." : "No sustained incident was selected in the current artifact.");
        selection = null; refresh(); return;
      }
      const p = data.incident_phases || {};
      const start = e.first_anomalous_at || record.started_at, end = e.last_anomalous_at || record.latest_affected_at;
      const degradation = range(start,end);
      const recovery = range(e.recovery_candidate_at,e.recovered_at || data.recovery_progress?.observed_through || p.after?.end);
      selection = {degradation,recovery,id:id || e.id};
      const day = valid(time(start)) ? time(start).toLocaleDateString(undefined,{month:"short",day:"numeric"}) : "";
      const sameDay = day && valid(time(end)) && time(start).toDateString() === time(end).toDateString();
      const bounds = sameDay ? day + " · " + briefTime(start) + "–" + briefTime(end) : fmt(start) + " to " + fmt(end);
      const state = labels[e.lifecycle_state] || "State unavailable";
      header(record.title || "Selected incident",bounds + " · " + state);
      const metrics = p.during?.representative_metrics;
      const before = p.before?.representative_metrics?.typical_p95_ms, during = metrics?.typical_p95_ms;
      const facts = [
        Number.isFinite(metrics?.sustained_bad_count) ? metrics.sustained_bad_count + " sustained bad samples" : null,
        Number.isFinite(before) && Number.isFinite(during) ? "Typical p95 " + before + " → " + during + " ms" : null,
      ].filter(Boolean);
      if (facts.length) body.append(el("p",facts.join(" · "),"incident-summary"));
      const evidence = el("details",null,"incident-full-evidence");
      evidence.append(el("summary","Show evidence"));
      body.append(evidence);
      if (e.recovered_at) body.append(el("p","Recovery recorded: " + fmt(e.recovered_at),"small"));
      if (degradation && !chartAvailable(degradation)) body.append(el("p","Outside the displayed chart window.","small"));
      claim(data,"Why it opened",[
        p.during?.summary,
        Number.isFinite(before) && Number.isFinite(during) ? "Typical p95: " + before + " ms before, " + during + " ms during." : null,
        Number.isFinite(metrics?.sustained_bad_count) ? metrics.sustained_bad_count + " samples met the sustain rule." : null,
        e.confirmed_at ? "Persistence recorded: " + fmt(e.confirmed_at) : null,
      ],degradation,[e.target_class]);
      const against = arr(data.evidence_argument?.evidence_against_broader_impact);
      claim(data,"What stayed healthy",against.length ? against : [arr(record.healthy_comparisons).join(", ") || "No healthy comparisons were recorded."],
        degradation,arr(data.scope_impact?.unaffected_comparison_groups).map(c => c.target_class).filter(Boolean));
      claim(data,e.lifecycle_state === "complete" ? "Why it closed" : "Recovery evidence",[
        p.after?.summary || "Recovery hasn’t been confirmed in this record.",
        e.lifecycle_state === "complete" && !e.recovery_probe_evidence ? "This record predates per-probe recovery verification." : null,
        ...Object.entries(e.recovery_probe_evidence || {}).map(([probe,r]) =>
          probe + ": " + r.healthy_sample_count + " qualifying samples through " + fmt(r.latest_healthy_at) + "."),
      ],recovery,[e.target_class]);
      const unknown = el("div",null,"incident-callout");
      unknown.append(el("strong","What we don’t know"),el("p",record.likely_issue && record.likely_issue !== "Unknown"
        ? "Likely issue: " + record.likely_issue + " (not an established root cause)."
        : "The available evidence does not establish a root cause."));
      if (historical || e.lifecycle_state === "complete") {
        unknown.append(el("p","Current application checks do not establish user impact during the incident."));
        const observed = data.health_dimensions?.observed_user_impact;
        if (typeof observed?.state === "string" && observed.state !== "unknown") unknown.append(el("p","Recorded user impact: " + observed.state.replaceAll("_"," ") + "."));
      } else if (record.user_facing_impact) unknown.append(el("p",record.user_facing_impact));
      for (const detail of arr(data.evidence_argument?.limiting_evidence)) unknown.append(el("p",detail));
      body.append(unknown);
      function list(title,items,format) {
        if (!items.length) return;
        const detail = el("details"), rows = el("ul");
        detail.append(el("summary",title));
        for (const item of items) rows.append(el("li",format(item)));
        detail.append(rows); body.append(detail);
      }
      list("Full incident timeline",arr(data.incident_replay?.milestones),item =>
        fmt(item.timestamp) + " · " + (item.title || "Recorded event") + ". " + (item.summary || ""));
      list("Checks to run if it recurs",arr(data.evidence_argument?.verification_steps),item => item);
      sourceRecord(data);
      while (evidence.nextSibling) evidence.append(evidence.nextSibling);
      refresh();
    }
    function renderHistory() {
      header("Incident history","Select a recorded incident to see its evidence here.");
      body.append(button("Open current incident",() => open(currentChoice)));
      const items = recent();
      if (!items.length) { body.append(el("p","No archived incidents are available.")); return; }
      for (const item of items.slice(offset,offset+12)) {
        if (idOf(item)) body.append(button((names[item.target_class] || "Incident") + " · " + fmt(item.first_anomalous_at),
          () => open({mode:"incident",event:idOf(item)}),"button-link incident-history-entry"));
      }
      if (offset) body.append(button("Newer",() => {offset-=12; renderHistory(); heading.focus();}));
      if (offset+12 < items.length) body.append(button("Older",() => {offset+=12; renderHistory(); heading.focus();}));
      body.append(el("p",(offset+1) + "–" + Math.min(items.length,offset+12) + " of " + items.length,"small"));
    }
    async function open(next,{writeUrl = true, focusPanel = true, trigger = null} = {}) {
      const generation = ++request;
      if (!choice) returnFocus = trigger || document.activeElement;
      choice = next; selection = focus = null;
      if (writeUrl) setRoute(next);
      header("Loading evidence…"); panelOpen(true);
      if (next.mode === "interval") {
        const span = range(next.start,next.end);
        selection = span ? {focus:span} : null;
        const data = span && await read("./interval_summary.json");
        if (request !== generation) return;
        const matches = span && time(data?.start)?.getTime() === span.start.getTime() && time(data?.end)?.getTime() === span.end.getTime();
        header("Selected interval",span ? fmt(next.start) + " to " + fmt(next.end) : "The interval link is incomplete.");
        if (matches) {
          body.append(el("p",data.summary || "The stored interval matches this selection."));
          for (const [label,fact] of [["Condition",data.overall_condition],["Confidence",data.confidence],["Likely issue",data.likely_issue]]) {
            if (typeof fact === "string") body.append(el("p",label + ": " + fact.replaceAll("_"," ")));
          }
          sourceRecord(data);
        } else if (span) body.append(el("p","No generated summary matches this exact interval. No current incident evidence was substituted."));
      } else {
        await refreshSources();
        if (request !== generation) return;
        if (next.mode === "history") { offset = 0; renderHistory(); }
        else if (next.mode === "current") renderIncident(current);
        else {
          const item = find(next.event), path = item?.snapshot_path;
          const data = typeof path === "string" && /^investigations\/[a-zA-Z0-9_-]+\.json$/.test(path) ? await read("./"+path) : null;
          if (request !== generation) return;
          renderIncident(data,true,idOf(item) || next.event);
        }
      }
      refresh();
      if (focusPanel) {
        panel.scrollIntoView({block:"nearest"});
        heading.focus({preventScroll:true});
      }
    }
    document.getElementById("incidentInspectorClose").addEventListener("click",() => close());
    for (const id of ["incidentHistoryButton","incidentInspectorHistory"])
      document.getElementById(id).addEventListener("click",() => open({mode:"history"}));
    for (const id of ["historicalEvidenceBadge","selectedBucketInvestigationLink"]) {
      document.getElementById(id)?.addEventListener("click",ev => {
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
        ev.preventDefault();
        const p = new URL(ev.currentTarget.href).searchParams;
        open(p.get("view") === "interval" ? {mode:"interval",start:p.get("start"),end:p.get("end")} : currentChoice,{trigger:ev.currentTarget});
      });
    }
    window.addEventListener("popstate",() => {
      const next = route();
      if (next) open(next,{writeUrl:false,focusPanel:false});
      else if (choice) close(false);
    });
    function spans(from,to) {
      const items = recent();
      const result = items.map(item => ({
        id:idOf(item),group:item.target_class,choice:{mode:"incident",event:idOf(item)},
        interval:range(item.first_anomalous_at,item.recovered_at),
        label:names[item.target_class] || "Incident",status:"Recovered",
      }));
      const e = current?.selected_event;
      if (e && (e.lifecycle_state !== "complete" ||
          !items.some(i => time(i.recovered_at)?.getTime() === time(e.recovered_at)?.getTime() && i.target_class === e.target_class))) {
        result.push({id:e.id,group:e.target_class,choice:currentChoice,label:current.incident_record?.title || "Current incident",
          status:labels[e.lifecycle_state] || "State unavailable",interval:range(e.first_anomalous_at,e.recovered_at || e.last_anomalous_at)});
      }
      return result.filter(s => s.id && s.interval && s.interval.end >= from && s.interval.start <= to);
    }
    const initial = route();
    if (initial) open(initial,{writeUrl:false,focusPanel:true});
    else refreshSources();
    return {open,close,spans,refreshSources,isOpen:() => choice !== null,
      highlight:() => ({...selection,focus:focus || selection?.focus}),isSelected:span => selection?.id === span.id};
  }
  window.PrimeIncidentInspector = {create};
})();
