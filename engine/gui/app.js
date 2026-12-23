"use strict";
const $ = (id) => document.getElementById(id);
const pages = {
  orders: [
    "Orders",
    "M4 4h16v16H4ZM8 9h8M8 14h5",
    ["Order", "Customer", "Placed", "Status", "Amount", "Actions"],
  ],
  products: [
    "Inventory",
    "M3 7l9-5 9 5v10l-9 5-9-5ZM3 7l9 5 9-5M12 12v10",
    ["SKU", "Product", "Price", "Available", "Reserved", "Actions"],
  ],
  returns: [
    "Returns",
    "M9 4 3 10l6 6M4 10h11a5 5 0 0 1 0 10h-3",
    ["Return", "Order", "Reason", "Status", "Refund", "Actions"],
  ],
  procurement: [
    "Purchasing",
    "M3 5h12v12H3ZM15 9h4l3 4v4h-7M9 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0M20 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0",
    ["Purchase", "Supplier", "Ordered", "Status", "Cost", "Actions"],
  ],
};
const names = {
  purchase: "New order",
  procure: "New purchase",
  ship: "Ship",
  deliver: "Deliver",
  cancel: "Cancel",
  return: "Return",
  approve: "Approve",
  complete: "Complete",
  reject: "Reject",
  receive: "Receive",
};
const actions = {
  confirmed: ["ship", "cancel"],
  processing: ["ship", "cancel"],
  shipped: ["deliver"],
  delivered: ["return"],
  pending: ["approve", "reject"],
  approved: ["complete"],
  ordered: ["receive"],
  partially_received: ["receive"],
};
let state,
  page = "orders",
  offset = 0,
  matches = null,
  current,
  timer;
const dialog = document.querySelector("dialog");
const money = (n) =>
  Number(n).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
const ref = (n) => "#" + String(n).padStart(4, "0");
const safe = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const options = (arr) =>
  arr
    .map(
      ([id, title]) =>
        '<option value="' + safe(id) + '">' + safe(title) + "</option>",
    )
    .join("");
const product = (id) => state.products.find((p) => p[0] === id);
const button = (action, id, label = names[action]) =>
  '<button data-action="' +
  action +
  '" data-key="' +
  id +
  '">' +
  label +
  "</button>";
async function request(payload) {
  const r = await fetch(
    payload ? "/action" : "/state",
    payload
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }
      : {},
  );
  const data = await r.json();
  if (!r.ok) throw Error(data.error || "Request failed");
  return data;
}
async function refresh(target = page) {
  state = await request();
  $("backend").textContent =
    state.backend === "coredb" ? "CoreDB connected" : "SQLite connected";
  $("mode").textContent = state.demo ? "Temporary demo" : "Persistent store";
  show(target);
}
function overview() {
  const active = state.orders.filter(
    (o) => !["cancelled", "delivered"].includes(o[2]),
  );
  const pending = state.returns.filter((o) =>
    ["pending", "approved"].includes(o[2]),
  ).length;
  const sum = state.revenue.reduce((n, r) => n + Number(r[1]), 0);
  const card = (title, value, detail) =>
    "<article><span>" +
    title +
    "</span><b>" +
    value +
    "</b><em>" +
    detail +
    "</em></article>";
  const graph = state.revenue
    .map(
      ([name, amount]) =>
        '<div class="chart">' +
        safe(name) +
        '<meter min="0" max="' +
        Math.max(1, ...state.revenue.map((r) => Number(r[1]))) +
        '" value="' +
        Number(amount) +
        '"></meter><output>' +
        money(amount) +
        "</output></div>",
    )
    .join("");
  $("overview").innerHTML =
    card("Gross sales", money(sum), "Before refunds · 2025–2099") +
    card(
      "Open orders",
      active.length,
      active.filter((o) => o[2] === "shipped").length + " in transit",
    ) +
    card(
      "Open returns",
      pending,
      state.returns.length +
        (state.returns.length === 1 ? " request to date" : " requests to date"),
    ) +
    "<article><span>Sales by category</span>" +
    (graph || "<em>No sales recorded</em>") +
    "</article>";
}
function show(target) {
  page = target;
  offset = 0;
  matches = null;
  $("error").textContent = "";
  const [title, , columns] = pages[page];
  $("title").textContent = title;
  $("eyebrow").textContent =
    "Operations / " + (page === "procurement" ? "Supply" : "Retail");
  document
    .querySelectorAll("nav button")
    .forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  $("new").disabled = false;
  $("new").textContent =
    "＋ " +
    (page === "procurement"
      ? "New purchase"
      : page === "returns"
        ? "New return"
        : "New order");
  $("head").innerHTML =
    "<tr>" + columns.map((x) => "<th>" + x + "</th>").join("") + "</tr>";
  overview();
  const inventory = page === "products";
  const states = [...new Set(state[page].map((r) => r[2]))];
  $("tools").innerHTML =
    '<input type="search" id="filter" aria-label="Search records" placeholder="' +
    (inventory
      ? "Product name, SKU or phrase"
      : "Search " + title.toLowerCase()) +
    '" ' +
    (inventory ? 'list="phrases"' : "") +
    ">" +
    (inventory
      ? '<datalist id="phrases">' +
        options(state.prompts.map((x) => [x, x])) +
        '</datalist><input type="number" aria-label="Maximum price" id="limit" min="0" value="200" title="Maximum price"><button id="semantic">Semantic search</button><button id="reset">Reset</button>'
      : '<select id="status" aria-label="Filter by status"><option value="">All statuses</option>' +
        options(states.map((s) => [s, s.replaceAll("_", " ")])) +
        "</select>");
  $("filter").oninput = () => {
    matches = null;
    offset = 0;
    render();
  };
  if (inventory) {
    $("limit").oninput = $("filter").oninput;
    $("semantic").onclick = semantic;
    $("reset").onclick = () => show(page);
    $("filter").onkeydown = (e) => {
      if (e.key === "Enter") semantic();
    };
  } else
    $("status").onchange = () => {
      offset = 0;
      render();
    };
  render();
}
async function semantic() {
  const text = $("filter").value.trim(),
    limit = $("limit").value || 200;
  const btn = $("semantic");
  if (!text || btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "Searching…";
  $("error").textContent = "";
  try {
    const data = await request({ action: "search", text, limit });
    if (
      btn.isConnected &&
      $("filter").value.trim() === text &&
      ($("limit").value || 200) === limit
    ) {
      matches = data.matches;
      offset = 0;
      render();
    }
  } catch (e) {
    $("error").textContent = e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = "Semantic search";
  }
}
function cells(arr) {
  return (
    "<tr>" +
    arr
      .map(
        (v, i) => '<td data-label="' + pages[page][2][i] + '">' + v + "</td>",
      )
      .join("") +
    "</tr>"
  );
}
function format(row) {
  const [id, name, status, amount, date, reserved] = row;
  if (page === "products")
    return cells([
      safe(status),
      safe(name),
      money(amount),
      Number(date),
      Number(reserved),
      button("purchase", id, "Sell"),
    ]);
  const isReturn = page === "returns";
  const tag =
    '<span class="badge ' +
    safe(status) +
    '">' +
    safe(status.replaceAll("_", " ")) +
    "</span>";
  const tools =
    (actions[status] || []).map((a) => button(a, id)).join("") || "—";
  return cells([
    ref(id),
    isReturn ? ref(name) : safe(name),
    isReturn ? safe(date || "—") : safe(String(date).slice(0, 10)),
    tag,
    money(amount),
    tools,
  ]);
}
function render() {
  const q = $("filter").value.trim().toLowerCase();
  const filtered = matches
    ? matches.map(product).filter(Boolean)
    : state[page].filter((row) => {
        if (
          page === "products" &&
          Number(row[3]) > Number($("limit").value || 200)
        )
          return false;
        if ($("status") && $("status").value && $("status").value !== row[2])
          return false;
        return [ref(row[0]), ...row].join(" ").toLowerCase().includes(q);
      });
  $("rows").innerHTML =
    filtered
      .slice(offset, offset + 10)
      .map(format)
      .join("") || '<tr><td colspan="6">No matching records</td></tr>';
  $("foot").innerHTML =
    "<span>" +
    (matches ? "Ranked results · " : "") +
    (filtered.length ? offset + 1 : 0) +
    "–" +
    Math.min(filtered.length, offset + 10) +
    " of " +
    filtered.length +
    '</span><div><button id="back">Previous</button><button id="next">Next</button></div>';
  $("back").disabled = offset === 0;
  $("next").disabled = offset + 10 >= filtered.length;
  $("back").onclick = () => {
    offset -= 10;
    render();
  };
  $("next").onclick = () => {
    offset += 10;
    render();
  };
}
function addLine(id) {
  let choices = state.products.map(([i, n, , , qty]) => [
    i,
    n + " · " + qty + " available",
  ]);
  if (["return", "receive"].includes(current.action)) {
    const lines = current.action === "receive" ? state.deliveries : state.sales;
    const totals = new Map();
    for (const [o, p, q] of lines)
      if (o === Number($("subject").value))
        totals.set(p, (totals.get(p) || 0) + q);
    choices = [...totals].map(([i, qty]) => [
      i,
      (product(i)?.[1] || ref(i)) +
        " · " +
        qty +
        (current.action === "return" ? " sold" : " pending"),
    ]);
  }
  const div = document.createElement("div");
  div.className = "line";
  div.innerHTML =
    '<select aria-label="Product" required>' +
    options(choices) +
    '</select><input aria-label="Quantity" type="number" min="1" max="1000000" value="1" required><button type="button" aria-label="Remove item">×</button>';
  if (id) div.querySelector("select").value = id;
  div.querySelector("button").onclick = () => {
    div.remove();
    sum();
  };
  $("lines").append(div);
  sum();
}
function items() {
  return Array.from(document.querySelectorAll(".line"), (el) => [
    Number(el.querySelector("select").value),
    Number(el.querySelector("input").value),
  ]);
}
function sum() {
  if (current.action === "purchase")
    $("total").textContent =
      "Total  " +
      money(
        items().reduce(
          (n, [id, q]) => n + Number(product(id)?.[3] || 0) * q,
          0,
        ),
      );
}
function start(action, key) {
  current = { action, key };
  $("problem").textContent = "";
  $("total").textContent = "";
  const [label, choices] =
    {
      purchase: ["Customer", state.customers],
      procure: ["Supplier", state.suppliers],
      return: [
        "Delivered order",
        state.orders
          .filter((o) => o[2] === "delivered")
          .map((o) => [o[0], ref(o[0]) + " · " + o[1]]),
      ],
      receive: [
        "Purchase order",
        state.procurement
          .filter((o) => o[2] !== "received")
          .map((o) => [o[0], ref(o[0]) + " · " + o[1]]),
      ],
    }[action] || [];
  $("heading").textContent =
    action === "return"
      ? "New return"
      : names[action] + (label ? "" : " " + ref(key));
  $("confirm").textContent =
    action === "purchase"
      ? "Confirm order"
      : action === "procure"
        ? "Place purchase"
        : action === "return"
          ? "Request return"
          : names[action];
  $("confirm").disabled = false;
  if (label) {
    $("fields").innerHTML =
      '<label for="subject">' +
      label +
      '</label><select id="subject" required>' +
      options(choices) +
      '</select><label>Product and quantity</label><div id="lines"></div><button id="add" type="button">＋ Add item</button>' +
      (action === "return"
        ? '<label for="reason">Reason</label><input id="reason" maxlength="180">'
        : "");
    if (key && action !== "purchase") $("subject").value = key;
    $("subject").onchange = () => {
      $("lines").replaceChildren();
      addLine();
    };
    $("add").onclick = () => addLine();
    if (choices.length) addLine(action === "purchase" ? key : null);
    else {
      $("problem").textContent = "No eligible records";
      $("confirm").disabled = true;
    }
  } else {
    const notes = {
      ship: "This releases the reserved units for shipment.",
      deliver: "The customer can request returns after delivery.",
      cancel: "All reserved items will go back into stock.",
      reject: "This releases the requested quantities for another return.",
      approve: "Complete the return after the items arrive.",
      complete: "This records the refund and puts the items back in stock.",
    };
    $("fields").innerHTML = '<p class="subtitle">' + notes[action] + "</p>";
  }
  dialog.showModal();
}
$("form").oninput = sum;
$("form").onsubmit = async (e) => {
  e.preventDefault();
  if ($("confirm").disabled) return;
  $("confirm").disabled = true;
  const data = { ...current };
  if ($("subject")) {
    data.key = Number($("subject").value);
    data.items = items();
    data.reason = $("reason")?.value;
  }
  try {
    await request(data);
  } catch (error) {
    $("problem").textContent = error.message;
    $("confirm").disabled = false;
    return;
  }
  dialog.close();
  $("toast").textContent = "Changes saved";
  $("toast").hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => ($("toast").hidden = true), 2600);
  try {
    await refresh(data.action === "return" ? "returns" : page);
  } catch (e) {
    $("error").textContent = "Saved. Reload to see the updated records.";
  }
};
$("dismiss").onclick = () => dialog.close();
$("new").onclick = () =>
  start(
    page === "procurement"
      ? "procure"
      : page === "returns"
        ? "return"
        : "purchase",
  );
$("rows").onclick = (e) => {
  const b = e.target.closest("button");
  if (b) start(b.dataset.action, Number(b.dataset.key));
};
for (const [id, [title, d]] of Object.entries(pages)) {
  const btn = document.createElement("button");
  btn.dataset.page = id;
  btn.innerHTML =
    '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"><path d="' +
    d +
    '"/></svg>' +
    title;
  btn.onclick = () => {
    if (state) show(id);
  };
  $("nav").append(btn);
}
refresh().catch((e) => ($("error").textContent = e.message));
