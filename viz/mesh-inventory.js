/* Render the existing minimized Mesh projection. No router calls or state inference. */
(() => {
  "use strict";
  const root = document.getElementById("meshInventory");
  const status = document.getElementById("meshInventoryStatus");
  const note = document.getElementById("meshInventoryNote");
  const rows = document.getElementById("meshInventoryRows");
  const open = new Set();
  const territories = [["main", "Main network"], ["iot", "IoT network"], ["unknown", "Network unknown"]];
  const backhaul = {wired:"Wired", "2_4_ghz":"2.4 GHz wireless", "5_ghz":"5 GHz wireless"};
  let rendered = null;
  const element = (tag, value, className) => {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    if (className) node.className = className;
    return node;
  };
  // Some devices report a numeric address as their friendly name.
  const safeName = (value, fallback) => {
    const name = typeof value === "string" ? value.trim().slice(0, 96) : "";
    const address = /(?:\d{1,3}\.){3}\d{1,3}/.test(name) ||
      /(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}/i.test(name) ||
      /(?:[0-9a-f]{0,4}:){2,}[0-9a-f:.]*/i.test(name);
    return name && !address && !/^[0-9a-f]{12}$/i.test(name)
      ? name : fallback;
  };
  const count = value => Number.isInteger(value) && value >= 0 ? value : null;
  function rowsFor(data) {
    const current = data?.latest_attempt, freshness = current?.freshness?.state;
    if (!["fresh","stale"].includes(freshness) || !["complete","partial"].includes(current?.source_status)) {
      return {summary:"Unavailable", note:"No usable Mesh inventory. This does not mean the mesh is offline.", nodes:[]};
    }
    const clients = current.client_summary, clientStatus = current.families?.clients?.status;
    const available = clients?.available === true && ["complete","partial"].includes(clientStatus);
    const total = available ? count(clients.total) : null;
    const partial = clientStatus === "partial";
    const date = new Date(current.collection_completed_at || "");
    const observedAt = Number.isFinite(date.getTime()) ? date.toLocaleString(undefined, {
      month:"short",day:"numeric",hour:"numeric",minute:"2-digit",timeZoneName:"short",
    }) : null;
    const details = Array.isArray(current.clients) && available ? current.clients : [];
    const inventory = Array.isArray(current.nodes) ? current.nodes : [];
    const list = inventory.filter(n => typeof n?.node_id === "string" && ["router","satellite"].includes(n.role));
    const keys = new Set(list.map(n => n.node_id));
    const belongs = (client,key) => client?.association_resolution === "resolved" && client.associated_node_id === key;
    const makeClients = clients => territories.map(([role,label]) => ({
      label, names:clients.filter(c => role === "unknown" ? !["main","iot"].includes(c?.network_role) : c.network_role === role)
        .map(c => safeName(c?.friendly_name,"Unnamed device")).sort((a,b) => a.localeCompare(b)),
    })).filter(g => g.names.length);
    let satellites = 0;
    const nodes = list.map(n => {
      const isRouter = n.role === "router";
      const defaultName = isRouter ? "Main router" : "Satellite " + (++satellites);
      const state = isRouter
        ? (n.collection_reachability === "confirmed" ? "Reachable" : "Status unknown")
        : (n.state === "online" ? "Online" : n.state === "offline" ? "Offline" : "Status unknown");
      const clientsObserved = total !== null ? count(clients.by_associated_node?.[n.node_id] ?? 0) : null;
      return {
        id:n.node_id, name:safeName(n.friendly_name,defaultName), state,
        link:isRouter ? null : (backhaul[n.backhaul_type] || "Backhaul unknown"),
        total:clientsObserved, groups:makeClients(details.filter(c => belongs(c,n.node_id))),
      };
    });
    if (total !== null) {
      const unmapped = total - nodes.reduce((sum, n) => sum + (n.total ?? 0),0);
      if (unmapped > 0) nodes.push({
        id:"unmapped", name:"Unmapped devices", state:null, link:null, total:unmapped,
        groups:makeClients(details.filter(c => c?.association_resolution !== "resolved" || !keys.has(c.associated_node_id))),
      });
    }
    const qualifiers = [];
    if (freshness === "stale") qualifiers.push("Stale snapshot");
    if (partial) qualifiers.push("Partial client inventory");
    if (current.families?.satellites?.status !== "complete") qualifiers.push("Satellite status incomplete");
    if (observedAt) qualifiers.push("Observed " + observedAt);
    return {
      summary:(total === null ? "Client count unavailable" : total + " clients observed") +
        (freshness === "stale" ? " · stale" : partial ? " · partial" : ""),
      note:qualifiers.join(" · "), nodes,
    };
  }
  function update(data) {
    if (root.hidden) return;
    const model = rowsFor(data);
    status.textContent = model.summary;
    note.textContent = model.note;
    const key = JSON.stringify(model.nodes);
    if (rendered === key) return;
    // Preserve focus and expanded nodes while a background poll replaces rows.
    const focused = [...rows.children].find(item => item.contains(document.activeElement));
    const focusIndex = focused ? [...rows.children].indexOf(focused) : -1;
    const focusedKey = focused?.meshKey;
    for (const item of rows.children) if (item.meshKey) {
      if (item.open) open.add(item.meshKey); else open.delete(item.meshKey);
    }
    const next = model.nodes.map(node => {
      const detail = element("details",null,"mesh-inventory-node");
      detail.meshKey = node.id;
      detail.open = open.has(node.id);
      const summary = element("summary");
      summary.append(element("strong",node.name));
      summary.append(element("span",[
        node.total === null ? "Client count unavailable" : node.total + (node.total === 1 ? " client" : " clients"),
        node.state,node.link,
      ].filter(Boolean).join(" · "),"small"));
      detail.append(summary);
      const content = element("div",null,"mesh-inventory-groups");
      for (const group of node.groups) {
        const list = element("ul");
        for (const name of group.names) list.append(element("li",name));
        content.append(element("h4",group.label),list);
      }
      const listed = node.groups.reduce((sum,g) => sum + g.names.length,0);
      if (!listed || (node.total !== null && listed < node.total)) {
        content.append(element("p",node.total === 0 ? "No clients observed on this node." :
          listed ? "Device list is incomplete." : "No device details available.","small"));
      }
      detail.append(content);
      return detail;
    });
    rows.replaceChildren(...next);
    if (focusIndex !== -1) {
      const target = next.find(item => item.meshKey === focusedKey) || next[Math.min(focusIndex,next.length-1)];
      (target?.querySelector("summary") || root.querySelector("summary")).focus({preventScroll:true});
    }
    rendered = key;
  }
  window.PrimeMeshInventory = {update};
})();
